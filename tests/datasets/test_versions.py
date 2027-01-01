import asyncio
import json
import uuid

import pytest
from sqlalchemy import delete, func, select

from api.v1.models import Dataset, TestCase
from api.v1.services import case_file, dataset
from tests.factories import create_workspace, sign_in_as


def _path(project, *parts) -> str:
    return "/".join([f"/api/v1/projects/{project.id}/datasets", *map(str, parts)])


async def _upload(client, project, rows: str, *parts, name="support", **params):
    params |= {"format": "csv"} | ({} if parts else {"name": name})
    return await client.post(
        _path(project, *parts), params=params, content=f"q,expected\n{rows}".encode()
    )


async def _create(client, project, rows="a,1\nb,2\nc,3\n", name="support") -> str:
    response = await _upload(client, project, rows, name=name)
    assert response.status_code == 201, response.text
    return response.json()["data"]["dataset"]["id"]


async def _page(client, project, dataset_id, number=1, **params) -> dict:
    path = _path(project, dataset_id, "versions", number, "cases")
    response = await client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _rows(client, project, dataset_id, number=1) -> list[tuple]:
    page = await _page(client, project, dataset_id, number)
    assert [case["position"] for case in page["cases"]] == list(
        range(len(page["cases"]))
    )
    return [(case["input"]["q"], case["expected"]) for case in page["cases"]]


async def _edit(client, project, dataset_id, base=1, **edits):
    return await client.post(
        _path(project, dataset_id, "edits"), json={"baseVersion": base, **edits}
    )


async def _ids(client, project, dataset_id, number=1) -> list[str]:
    page = await _page(client, project, dataset_id, number)
    return [case["id"] for case in page["cases"]]


def _case(q, expected=None) -> dict:
    return {"input": {"q": q}, "expected": expected}


async def test_a_new_file_makes_a_new_version(client, project):
    dataset_id = await _create(client, project)
    second = await _upload(client, project, "d,4\n", dataset_id, "versions")
    assert second.status_code == 201
    assert second.json()["data"]["version"]["number"] == 2

    assert await _rows(client, project, dataset_id, 1) == [
        ("a", "1"),
        ("b", "2"),
        ("c", "3"),
    ]
    assert await _rows(client, project, dataset_id, 2) == [("d", "4")]
    versions = (await client.get(_path(project, dataset_id, "versions"))).json()["data"]
    assert [(v["number"], v["caseCount"]) for v in versions] == [(2, 1), (1, 3)]

    invalid = await _upload(client, project, "d,4,5\n", dataset_id, "versions")
    assert invalid.json()["error"] == "invalid_rows"
    listed = (await client.get(_path(project))).json()["data"]
    assert listed[0]["lastVersion"] == versions[0]


async def test_datasets_are_listed_by_name_with_their_last_version(client, project):
    await _create(client, project, name="b")
    first = await _create(client, project, name="a")
    await _upload(client, project, "d,4\n", first, "versions")
    listed = (await client.get(_path(project))).json()["data"]
    assert [
        (d["name"], d["lastVersion"]["number"], d["lastVersion"]["caseCount"])
        for d in listed
    ] == [("a", 2, 1), ("b", 1, 3)]


async def test_cases_come_a_page_at_a_time(client, project):
    dataset_id = await _create(client, project, "a,\nb,\nc,\nd,\n")
    first = await _page(client, project, dataset_id, limit=2)
    assert ([c["input"]["q"] for c in first["cases"]], first["nextStart"]) == (
        ["a", "b"],
        2,
    )
    second = await _page(client, project, dataset_id, limit=2, start=2)
    assert ([c["input"]["q"] for c in second["cases"]], second["nextStart"]) == (
        ["c", "d"],
        None,
    )
    assert await _page(client, project, dataset_id, start=9) == {
        "cases": [],
        "nextStart": None,
    }


@pytest.mark.parametrize(
    "end, status",
    [
        ("versions/2/cases", 404),
        ("versions/0/cases", 422),
        ("versions/99999999999/cases", 422),
        ("versions/1/cases?limit=201", 422),
        ("versions/1/cases?start=99999999999", 422),
    ],
)
async def test_cases_that_cant_be_listed(client, project, end, status):
    dataset_id = await _create(client, project)
    response = await client.get(_path(project, dataset_id, end))
    assert response.status_code == status


async def test_edits_make_a_new_version(client, project):
    dataset_id = await _create(client, project)
    a, b, _ = await _ids(client, project, dataset_id)
    response = await _edit(
        client,
        project,
        dataset_id,
        add=[_case("d", {"any": ["json", 1.5, None]})],
        change=[{"id": b, **_case("b", "two")}],
        remove=[a],
    )
    assert response.status_code == 201, response.text
    version = response.json()["data"]["version"]
    assert (version["number"], version["caseCount"]) == (2, 3)
    assert await _rows(client, project, dataset_id, 2) == [
        ("b", "two"),
        ("c", "3"),
        ("d", {"any": ["json", 1.5, None]}),
    ]
    assert await _rows(client, project, dataset_id, 1) == [
        ("a", "1"),
        ("b", "2"),
        ("c", "3"),
    ]


async def test_edits_to_an_older_version_are_refused(client, project):
    dataset_id = await _create(client, project)
    edits = [
        _edit(client, project, dataset_id, add=[_case(f"new {n}")]) for n in range(4)
    ]
    responses = await asyncio.gather(*edits)
    assert sorted(r.status_code for r in responses) == [201, 409, 409, 409]
    refused = next(r for r in responses if r.status_code == 409).json()
    assert (refused["error"], refused["last_version"]) == ("version_outdated", 2)
    assert len(await _rows(client, project, dataset_id, 2)) == 4


async def test_files_sent_at_once_each_get_a_version(client, project):
    dataset_id = await _create(client, project)
    responses = await asyncio.gather(
        *[_upload(client, project, f"{n},\n", dataset_id, "versions") for n in range(4)]
    )
    numbers = [r.json()["data"]["version"]["number"] for r in responses]
    assert sorted(numbers) == [2, 3, 4, 5]


async def test_invalid_edits_are_all_listed(client, session, project, caplog):
    dataset_id = await _create(client, project)
    a, b, c = await _ids(client, project, dataset_id)

    response = await _edit(
        client,
        project,
        dataset_id,
        change=[{"id": a, **_case("a", "1")}, {"id": b, **_case("c", "3")}],
        add=[_case(" "), _case("new"), _case("new"), _case("private\0text")],
    )
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_edits"
    # The first replaces a case with the same thing, which is harmless.
    assert [(e["field"], e["type"]) for e in response.json()["errors"]] == [
        ("change.1", "duplicate"),
        ("add.0", "no_input"),
        ("add.2", "duplicate"),
        ("add.3", "invalid_value"),
    ]
    assert "private" not in response.text + caplog.text

    missing = str(uuid.uuid4())
    response = await _edit(
        client,
        project,
        dataset_id,
        change=[{"id": a, **_case("x")}],
        remove=[a, missing, c],
    )
    assert [(e["field"], e["type"]) for e in response.json()["errors"]] == [
        ("remove.0", "edited_twice"),
        ("remove.1", "case_not_found"),
    ]

    response = await _edit(client, project, dataset_id, remove=[a, b, c])
    assert [e["type"] for e in response.json()["errors"]] == ["no_cases"]
    long = "x" * case_file.MAX_LINE_LENGTH
    response = await _edit(client, project, dataset_id, add=[_case(long)])
    assert [e["type"] for e in response.json()["errors"]] == ["too_long"]
    assert await session.scalar(select(func.count()).select_from(TestCase)) == 3


async def test_a_removed_case_can_be_added_again(client, project):
    dataset_id = await _create(client, project)
    a, *_ = await _ids(client, project, dataset_id)
    response = await _edit(
        client, project, dataset_id, remove=[a], add=[_case("a", "1")]
    )
    assert response.status_code == 201
    assert (await _rows(client, project, dataset_id, 2))[-1] == ("a", "1")


@pytest.mark.parametrize(
    "limit, size", [("MAX_CASES", 3), ("MAX_VALUES", 15), ("MAX_SAVED_BYTES", 60)]
)
async def test_edits_cant_pass_the_limits_of_a_file(
    client, project, monkeypatch, limit, size
):
    dataset_id = await _create(client, project)
    monkeypatch.setattr(dataset, limit, size)
    response = await _edit(client, project, dataset_id, add=[_case("d")])
    assert [e["type"] for e in response.json()["errors"]] == ["too_many"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"add": [_case("x")]},
        {"baseVersion": 1},
        {"baseVersion": 0, "add": [_case("x")]},
        # Otherwise it would drop the right answer without a word.
        {"baseVersion": 1, "change": [{"id": str(uuid.uuid4()), "input": {"q": "x"}}]},
        {"baseVersion": 1, "add": [{"input": "x"}]},
        {"baseVersion": 1, "add": [{"input": {"q": "x"}, "expectd": "y"}]},
        {"baseVersion": 1, "add": [_case("x")], "removed": []},
    ],
)
async def test_an_edit_that_makes_no_sense_is_refused(client, project, body):
    dataset_id = await _create(client, project)
    response = await client.post(_path(project, dataset_id, "edits"), json=body)
    assert response.status_code == 422
    assert response.json()["error"] == "validation_failed"


async def test_a_dataset_can_be_renamed(client, project):
    dataset_id = await _create(client, project)
    await _create(client, project, name="taken")
    path = _path(project, dataset_id)
    renamed = await client.patch(path, json={"name": " new "})
    assert renamed.json()["data"]["name"] == "new"
    refused = await client.patch(path, json={"name": "taken"})
    assert (refused.status_code, refused.json()["error"]) == (409, "name_taken")


async def test_a_dataset_can_be_deleted_until_a_run_uses_it(client, session, project):
    dataset_id = await _create(client, project)
    await _upload(client, project, "d,4\n", dataset_id, "versions")
    assert (await client.delete(_path(project, dataset_id))).status_code == 200
    assert (await client.delete(_path(project, dataset_id))).status_code == 404
    for table in (Dataset, TestCase):
        assert await session.scalar(select(func.count()).select_from(table)) == 0

    workspace = await create_workspace(session)
    await sign_in_as(client, session, workspace.project.owner_id)
    path = _path(workspace.project, workspace.dataset_version.dataset_id)
    refused = await client.delete(path)
    assert (refused.status_code, refused.json()["error"]) == (409, "dataset_in_use")
    assert await session.scalar(select(func.count()).select_from(TestCase)) == 1


async def test_another_projects_dataset_looks_missing(client, session, project):
    await _create(client, project)
    other = await create_workspace(session)
    await session.commit()
    theirs = other.dataset_version.dataset_id

    for response in (
        await client.get(_path(project, theirs, "versions")),
        await client.get(_path(project, theirs, "versions", 1, "cases")),
        await _upload(client, project, "a,\n", theirs, "versions"),
        await _edit(client, project, theirs, add=[_case("x")]),
        await _edit(client, project, theirs, remove=[str(other.case.id)]),
        await client.patch(_path(project, theirs), json={"name": "mine"}),
        await client.delete(_path(project, theirs)),
    ):
        assert response.status_code == 404
        assert response.json()["error"] == "not_found"
    listed = (await client.get(_path(project))).json()["data"]
    assert [d["name"] for d in listed] == ["support"]


async def test_length_is_counted_in_characters(client, project):
    """However many bytes each takes, or an uploaded case couldn't be edited."""
    dataset_id = await _create(client, project)
    edit = await _edit(client, project, dataset_id, add=[_case("語" * 300_000)])
    assert edit.status_code == 201, edit.text


async def test_numbers_are_compared_as_they_are_saved(client, project):
    numbers = [1e16, 1.5e300, -0.0, 1e-7, 0.1, 5]
    rows = "\n".join(json.dumps({"input": {"q": n}}) for n in numbers)
    response = await client.post(
        _path(project), params={"name": "n", "format": "jsonl"}, content=rows
    )
    dataset_id = response.json()["data"]["dataset"]["id"]
    edit = await _edit(client, project, dataset_id, add=[_case(n) for n in numbers])
    assert [e["type"] for e in edit.json()["errors"]] == ["duplicate"] * len(numbers)


async def test_a_dataset_deleted_during_a_change_looks_missing(
    client, session, project
):
    path = _path(project, await _create(client, project))
    # Deleted, but not yet for the others.
    await session.execute(delete(Dataset))
    changes = [
        asyncio.create_task(client.patch(path, json={"name": "new"})),
        asyncio.create_task(client.delete(path)),
        asyncio.create_task(
            client.post(f"{path}/edits", json={"baseVersion": 1, "add": [_case("x")]})
        ),
    ]
    await asyncio.sleep(0.5)
    assert not any(change.done() for change in changes)
    await session.commit()
    assert [r.status_code for r in await asyncio.gather(*changes)] == [404] * 3


async def test_a_full_dataset_can_be_edited(client, project):
    rows = "".join(f"question {n},\n" for n in range(case_file.MAX_CASES))
    dataset_id = await _create(client, project, rows)
    first, *_ = await _ids(client, project, dataset_id)
    edit = await _edit(client, project, dataset_id, remove=[first], add=[_case("new")])
    assert edit.status_code == 201
    assert edit.json()["data"]["version"]["caseCount"] == case_file.MAX_CASES
    last = await _page(client, project, dataset_id, 2, start=case_file.MAX_CASES - 1)
    assert [case["input"]["q"] for case in last["cases"]] == ["new"]
