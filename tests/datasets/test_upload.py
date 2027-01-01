import asyncio
import json
import tracemalloc

import pytest
from sqlalchemy import func, select

from api.v1.models import Dataset, TestCase
from api.v1.services import case_file
from scripts.export_openapi import render_contract
from tests.factories import create_project, sign_in_as

CSV = "question,tone,expected\nWhere is it?,kind,Ask for the number\nHi,kind,\n"


async def _upload(client, project, content, format="csv", name="support", **params):
    return await client.post(
        f"/api/v1/projects/{project.id}/datasets",
        params={"name": name, "format": format, **params},
        content=content.encode() if isinstance(content, str) else content,
    )


async def _cases(session) -> list[tuple]:
    rows = await session.execute(
        select(TestCase.input, TestCase.expected).order_by(TestCase.position)
    )
    return [tuple(row) for row in rows]


def _problems(response) -> list[tuple[int, str]]:
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_rows"
    return [(row["line"], row["problem"]) for row in response.json()["invalid_rows"]]


async def test_a_csv_file_becomes_a_dataset(client, session, project):
    response = await _upload(client, project, CSV, name=" support ")

    assert response.status_code == 201
    data = response.json()["data"]
    assert data["dataset"]["name"] == "support"
    assert (data["version"]["number"], data["version"]["caseCount"]) == (1, 2)
    assert (data["invalidRows"], data["invalidCount"]) == ([], 0)
    assert await _cases(session) == [
        ({"question": "Where is it?", "tone": "kind"}, "Ask for the number"),
        ({"question": "Hi", "tone": "kind"}, None),
    ]


async def test_a_jsonl_file_keeps_its_types(client, session, project):
    rows = [
        {"input": {"n": 1, "items": ["a", None]}, "expected": {"ok": True}},
        {"input": {"n": 1.5, "text": "line\u2028break 🙂"}, "expected": None},
        {"input": {"n": True}},
    ]
    content = "\r\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
    response = await _upload(client, project, content + "\n\n", "jsonl")

    assert response.status_code == 201, response.text
    assert await _cases(session) == [
        (row["input"], row.get("expected")) for row in rows
    ]
    # No right answer is a database null, which a query can look for.
    missing = select(func.count()).where(TestCase.expected.is_(None))
    assert await session.scalar(missing) == 2


@pytest.mark.parametrize(
    "content",
    [
        "\ufeffquestion;Expected\r\nHi, there;Hello\r\n;\r\n\r\n",
        "question\texpected\nHi, there\tHello\n",
        'expected," question "\nHello,"Hi, there"',
        "question;expected\rHi, there;Hello\r",
        '"question";"expected"\n"Hi, there";"Hello"',
    ],
)
async def test_files_as_spreadsheets_save_them(client, session, project, content):
    assert (await _upload(client, project, content)).status_code == 201
    assert await _cases(session) == [({"question": "Hi, there"}, "Hello")]


async def test_a_cell_can_hold_lines_quotes_and_long_text(client, session, project):
    long = "x" * 200_000
    content = f'question,expected\n"one\ntwo ""quoted""",{long}\nlast\n'
    # The line is counted in the file, where the first case takes two.
    assert _problems(await _upload(client, project, content)) == [
        (4, "wrong_column_count")
    ]
    response = await _upload(client, project, content, skipInvalid=True)
    assert response.status_code == 201
    assert await _cases(session) == [({"question": 'one\ntwo "quoted"'}, long)]


async def test_invalid_csv_rows_are_listed(client, session, project):
    content = (
        "question,expected\n"
        "fine,yes\n"
        "too,many,cells\n"
        ",an answer to nothing\n"
        "fine,yes\n"
        "fine,no\n"
        '"bad"quote,x\n'
        "nul\0,x\n"
        "also fine,\n"
    )
    response = await _upload(client, project, content)
    assert _problems(response) == [
        (3, "wrong_column_count"),
        (4, "no_input"),
        (5, "duplicate"),
        (7, "bad_quotes"),
        (8, "invalid_value"),
    ]
    assert response.json()["invalid_rows"][2]["message"] == "The same as line 2"
    assert await session.scalar(select(func.count()).select_from(Dataset)) == 0

    saved = await _upload(client, project, content, skipInvalid=True)
    assert saved.status_code == 201
    data = saved.json()["data"]
    assert (data["version"]["caseCount"], data["invalidCount"]) == (3, 5)
    assert len(data["invalidRows"]) == 5


async def test_invalid_jsonl_rows_are_listed(client, project):
    lines = [
        ('{"input": {"q": 1}}', None),
        ('{"input": {"q": 1.0}}', None),
        ('{"input": {"q": 1}, "expected": null}', "duplicate"),
        ("{", "invalid_json"),
        ('{"input": {"q": NaN}}', "invalid_value"),
        ('{"input": {"q": 1e999}}', "invalid_value"),
        ('{"input": {"q": "\\u0000"}}', "invalid_value"),
        ('{"input": {"q": "\\ud800"}}', "invalid_value"),
        ('{"input": {"\\u0000": 1}}', "invalid_value"),
        ('{"input": {"q": 1}, "expected": ["\\u0000"]}', "invalid_value"),
        ('{"input": {"q": ' + "[" * 60 + "]" * 60 + "}}", "invalid_value"),
        ("[" * 100_000, "invalid_json"),
        ('{"input": {"q": "' + "x" * 1_000_000 + '"}}', "too_long"),
        ('{"input": {"q": ' + "9" * 5000 + "}}", "invalid_json"),
        ('{"input": {"q": 1, "q": 2}}', "invalid_json"),
        ("[1]", "wrong_shape"),
        ('{"q": 1}', "wrong_shape"),
        ('{"input": "q"}', "wrong_shape"),
        ('{"input": {"q": 1}, "expectd": 1}', "wrong_shape"),
        ('{"input": {" ": 1}}', "wrong_shape"),
        ('{"input": {}}', "no_input"),
        ('{"input": {"q": " ", "r": null}}', "no_input"),
    ]
    response = await _upload(client, project, "\n".join(l for l, _ in lines), "jsonl")
    assert _problems(response) == [
        (number, problem) for number, (_, problem) in enumerate(lines, 1) if problem
    ]


async def test_only_the_first_invalid_rows_are_listed(client, project):
    response = await _upload(client, project, "{\n" * 150, "jsonl", skipInvalid=True)
    # Skipping them all would leave nothing to save.
    assert len(_problems(response)) == 100
    assert response.json()["invalid_count"] == 150


@pytest.mark.parametrize(
    "content, format",
    [
        ("", "csv"),
        ("", "jsonl"),
        ("\n\n", "jsonl"),
        ("question,expected\n", "csv"),
        ("question,,expected\na,b,c", "csv"),
        ("question,question\na,b", "csv"),
        ("Expected,expected,q\na,b,c", "csv"),
        ("expected\nyes", "csv"),
        ('"question\na', "csv"),
        ("caf\xe9\nx".encode("latin-1"), "csv"),
        ("q\nx".encode("utf-16"), "csv"),
    ],
)
async def test_a_file_that_cant_be_read_is_refused(client, project, content, format):
    response = await _upload(client, project, content, format)
    assert response.status_code == 400
    assert response.json()["error"] == "unreadable_file"


async def test_row_contents_never_reach_the_log_or_the_error(client, project, caplog):
    secret = "private-51f0"
    for content, format in (
        (f'q,expected\n{secret},1,2\n"{secret}"x,1\n', "csv"),
        (f'{{"input": "{secret}"}}\n{{"{secret}": 1}}\n{secret}', "jsonl"),
        (f"{secret},{secret}\n", "csv"),
    ):
        response = await _upload(client, project, content, format)
        assert response.status_code == 400
        assert secret not in response.text
    assert secret not in caplog.text
    assert secret not in str([record.__dict__ for record in caplog.records])


async def test_a_large_file_is_refused_before_it_all_arrives(client, project):
    sent = 0

    async def endless():
        nonlocal sent
        while sent < 100:
            sent += 1
            yield b"x" * 1_000_000

    response = await _upload(client, project, endless())
    assert response.status_code == 413
    assert response.json()["error"] == "file_too_large"
    assert sent < 15


async def test_the_most_cases_allowed(client, session, project):
    rows = "".join(f"question {n}\n" for n in range(case_file.MAX_CASES))
    refused = await _upload(client, project, f"q\n{rows}one more\n")
    assert refused.json()["error"] == "unreadable_file"

    assert (await _upload(client, project, f"q\n{rows}")).status_code == 201
    cases = await _cases(session)
    assert len(cases) == case_file.MAX_CASES
    assert cases[-1] == ({"q": f"question {case_file.MAX_CASES - 1}"}, None)


async def test_a_name_belongs_to_one_dataset_in_a_project(client, session, project):
    responses = await asyncio.gather(*[_upload(client, project, CSV) for _ in range(4)])
    assert sorted(r.status_code for r in responses) == [201, 409, 409, 409]
    again = await _upload(client, project, CSV)
    assert again.json()["error"] == "name_taken"
    assert len(await _cases(session)) == 2

    other = await create_project(session)
    await sign_in_as(client, session, other.owner_id)
    assert (await _upload(client, other, CSV)).status_code == 201


@pytest.mark.parametrize(
    "params", [{"name": " "}, {"name": "n" * 201}, {"format": "xlsx"}]
)
async def test_an_upload_needs_a_name_and_a_format(client, project, params):
    response = await _upload(client, project, CSV, **params)
    assert response.status_code == 422


@pytest.mark.parametrize(
    "content",
    [
        'q,expected\nok,1\n"open,x\n' + "fine,1\n" * 3,
        'q,expected\n"open,x\na,1\nb,2\n"c",3\nd,4\n',
    ],
)
async def test_rows_lost_to_an_open_quote_are_never_skipped(
    client, session, project, content
):
    response = await _upload(client, project, content, skipInvalid=True)
    assert response.status_code == 400
    assert response.json()["error"] == "unreadable_file"
    assert "line " in response.json()["message"]
    assert await _cases(session) == []


@pytest.mark.parametrize(
    "content, names",
    [
        (
            "question (who, what, where);expected\nHi;Yes",
            ["question (who, what, where)"],
        ),
        ('"long\nname";expected\nHi;Yes', ["long\nname"]),
        ("a;b\n1;2\n3;4\n5;6\n", ["a", "b"]),
        ("note; or not,b\n1,2\n", ["b", "note; or not"]),
        ("question\nYes, or no?\n", None),
        # Most rows agree, and the others are listed.
        ("a;b\n1;2\n3;4\n5\n", None),
    ],
)
async def test_the_separator_is_the_one_most_rows_agree_on(
    client, session, project, content, names
):
    response = await _upload(client, project, content)
    if names is None:
        assert [problem for _, problem in _problems(response)] == ["wrong_column_count"]
    else:
        assert response.status_code == 201, response.text
        assert sorted((await _cases(session))[0][0]) == names


async def test_an_unclear_separator_is_asked_for(client, session, project):
    content = "question; be brief\nHi; there\nYo\n"
    response = await _upload(client, project, content, skipInvalid=True)
    assert response.json()["error"] == "unreadable_file"
    assert "delimiter" in response.json()["message"]

    saved = await _upload(client, project, content, delimiter="comma")
    assert saved.status_code == 201
    assert await _cases(session) == [
        ({"question; be brief": "Hi; there"}, None),
        ({"question; be brief": "Yo"}, None),
    ]


async def test_a_form_is_refused(client, session, project):
    response = await client.post(
        f"/api/v1/projects/{project.id}/datasets",
        params={"name": "support", "format": "csv", "skipInvalid": True},
        files={"file": ("cases.csv", b"question\nHi\n", "text/csv")},
    )
    assert response.status_code == 415
    assert response.json()["error"] == "unsupported_media_type"


@pytest.mark.parametrize(
    "content, format",
    [
        ('{"input": {"q": [' + "[]," * 300_000 + "0]}}\n", "jsonl"),
        ("x" + "," * 999_990 + "\n", "csv"),
        ("\n".join(",".join(f"c{n}" for n in range(1000)) for _ in range(1)), "csv"),
    ],
)
def test_a_file_of_tiny_values_cant_fill_the_memory(content, format):
    copies = case_file.MAX_FILE_BYTES // len(content)
    if format == "jsonl":
        data = "".join(content.replace("q", f"q{n}") for n in range(copies - 1))
    elif content.startswith("c0"):
        data = content + "".join("\n" + str(n) + "," * 999 for n in range(9000))
    else:
        data = content * copies
    tracemalloc.start()
    try:
        with pytest.raises(case_file.UnreadableFile):
            case_file.read_cases(data.encode(), case_file.CaseFormat(format))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 200_000_000


async def test_a_long_column_name_cant_fill_the_database(client, session, project):
    """It's repeated in every case."""
    content = "q" * 900_000 + "\n" + "".join(f"{n}\n" for n in range(9000))
    response = await _upload(client, project, content)
    assert response.json()["error"] == "unreadable_file"
    assert await _cases(session) == []


def test_the_contract_doesnt_promise_rows_for_every_invalid_file():
    schema = json.loads(render_contract())["components"]["schemas"]
    required = schema["InvalidFileResponse"]["required"]
    assert set(required) == {"success", "status_code", "message", "error"}
