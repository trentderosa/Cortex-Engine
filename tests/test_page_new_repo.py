"""Create New Repo on the page (see test_page_history.py)."""
import pytest

from tests.test_new_repo import home, hub, pytestmark as needs_git  # noqa: F401
from tests.test_page_history import open_page, page, pytestmark, server  # noqa: F401
from tests.test_page_local_agent import local_only  # noqa: F401

SHOWN = "['newRepoSection', 'planRepoBtn', 'createRepoBtn', 'cancelRepoBtn'].map(id => byId(id).style.display)"
ROWS = "byId('newRepoPlan').children.map(li => li.textContent)"


@pytest.fixture
def lab(page):  # noqa: F811
    page.run("setMode('code')")
    page.run("createProject('Lab')")
    return page


def look(page, name):  # noqa: F811
    page.run(f"(newRepoInputEl.value = '{name}', byId('planRepoBtn').click())")


def test_the_card_comes_first_and_cancel_makes_nothing(lab, hub, home):  # noqa: F811
    assert lab.run(SHOWN) == ["", "", "none", "none"] and hub.calls == []
    look(lab, "lab")
    assert lab.run(ROWS)[0] == "Private repository on GitHub: trent/lab" and f"Folder: {home}/code/lab" in lab.run(ROWS)
    assert lab.run(SHOWN) == ["", "none", "", ""]
    lab.run("byId('cancelRepoBtn').click()")
    assert lab.run(SHOWN) == ["", "", "none", "none"] and lab.run(ROWS) == [] and hub.created == [] and list(home.iterdir()) == []


def test_after_the_click_it_is_attached(lab, hub, home):  # noqa: F811
    look(lab, "lab")
    lab.run("byId('createRepoBtn').click()")
    assert hub.created and lab.run("byId('localFolderPath').textContent") == str(home / "code/lab")
    assert "Created and attached: https://github.com/trent/lab" == lab.run("localFolderStatusEl.textContent") and lab.run(SHOWN)[0] == "none"
    assert "connected to trent/lab (private) as trent" in lab.run("byId('githubText').textContent")


def test_the_result_is_not_lost_when_another_project_is_open(lab, hub, home):  # noqa: F811
    first = lab.run("activeProjectId")
    lab.run(f"newRepoNews.set('{first}', 'It failed.')")
    lab.run("createProject('Other')")
    assert lab.run("localFolderStatusEl.textContent") == ""
    lab.run(f"(activeProjectId = '{first}', renderLocalFolder(projects.find(p => p.id === activeProjectId)))")
    assert lab.run("[localFolderStatusEl.textContent, newRepoNews.size]") == ["It failed.", 0]


def test_a_problem_is_shown(lab, hub, home):  # noqa: F811
    look(lab, "../x")
    assert "lowercase letters" in lab.run("byId('newRepoStatus').textContent") and lab.run(SHOWN) == ["", "", "none", "none"]
    look(lab, "lab")
    hub.does(create="refused")
    lab.run("byId('createRepoBtn').click()")
    assert "Could not create" in lab.run("byId('newRepoStatus').textContent") and lab.run(SHOWN) == ["", "", "none", "none"]
