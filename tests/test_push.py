import os

from repowatch.sync import plan_push, push_all


def _results(world, cfg, apply=False, **kw):
    return {r.name: r for r in push_all(str(world.code), cfg, apply=apply, **kw)}


def _texts(res):
    return [s.text for s in res.steps]


def _head(world, rel):
    return world.git(world.code / rel, "rev-parse", "HEAD")


def test_dry_run_changes_nothing(world, cfg):
    before = world.bare_tip("github", "cli-tool")
    r = _results(world, cfg)
    assert any("github +2 from local" in t for t in _texts(r["cli-tool"]))
    assert any("gitea +2 from local" in t for t in _texts(r["cli-tool"]))
    assert world.bare_tip("github", "cli-tool") == before
    assert all(s.ok is None for res in r.values() for s in res.steps)


def test_apply_pushes_to_every_remote(world, cfg3):
    world.add_backup(world.code / "cli-tool", "cli-tool")
    r = _results(world, cfg3, apply=True)
    assert not [s for res in r.values() for s in res.failed]
    assert [s.text.split(":")[1].split()[0] for s in r["cli-tool"].actions] == ["github", "gitea", "backup"]

    head = _head(world, "cli-tool")
    assert {world.bare_tip(h, "cli-tool") for h in ("github", "gitea", "backup")} == {head}

    again = _results(world, cfg3, apply=True)
    assert sum(len(res.actions) for res in again.values()) == 0


def test_refuses_what_it_should(world, cfg):
    r = _results(world, cfg, apply=True)

    # local is behind github: nothing is pushed anywhere
    tracker = r["work/tracker"]
    assert any("github is 1 commit(s) ahead of local" in t for t in _texts(tracker))
    assert not tracker.actions

    # local and github have diverged: github is flagged, and gitea is held back with it
    analysis = r["work/analysis"]
    assert any("github has diverged from local" in t for t in _texts(analysis))
    assert any("not pushed to gitea" in t for t in _texts(analysis))
    assert not analysis.actions

    assert r["display"].skipped == "detached HEAD"
    assert any("unreachable" in t for t in _texts(r["firmware"]))


def test_secondaries_wait_when_the_primary_refuses(world, cfg):
    hook = world.root / "remotes" / "github" / "acme" / "cli-tool.git" / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho 'protected branch' >&2\nexit 1\n", newline="\n")
    os.chmod(hook, 0o755)
    before = world.bare_tip("gitea", "cli-tool")

    res = plan_push(str(world.code / "cli-tool"), str(world.code), cfg, apply=True)
    assert [s.ok for s in res.actions] == [False]
    assert any("not pushed to gitea" in t and "refused" in t for t in _texts(res))
    assert world.bare_tip("gitea", "cli-tool") == before


def test_remote_filter(world, cfg):
    r = _results(world, cfg, apply=True, names=["cli-tool"], remotes=["gitea"])
    assert [s.text for s in r["cli-tool"].actions] == [s.text for s in r["cli-tool"].steps]
    assert len(r["cli-tool"].actions) == 1 and "gitea +2 from local" in r["cli-tool"].actions[0].text
    assert world.bare_tip("gitea", "cli-tool") == _head(world, "cli-tool")
    assert world.bare_tip("github", "cli-tool") != _head(world, "cli-tool")

    nothing = _results(world, cfg, names=["cli-tool"], remotes=["nope"])
    assert "no remote to push to" in nothing["cli-tool"].skipped


def test_unlisted_remote_only_pushed_when_named(world, cfg):
    repo = world.code / "cli-tool"
    world.add_backup(repo, "cli-tool")                  # "backup" isn't in mirror_labels
    r = _results(world, cfg, names=["cli-tool"])
    assert not any("backup" in t for t in _texts(r["cli-tool"]))
    r = _results(world, cfg, names=["cli-tool"], remotes=["backup"])
    assert any("backup +2 from local" in t for t in _texts(r["cli-tool"]))


def test_new_branch_is_created_everywhere_and_tracks_the_primary(world, cfg):
    repo = world.code / "core-lib"
    world.git(repo, "checkout", "-qb", "feature/new")
    world.commit(repo, "new work")

    res = plan_push(str(repo), str(world.code), cfg, apply=True)
    assert not res.failed
    assert any("feature/new: create on github" in t for t in _texts(res))
    assert any("feature/new: create on gitea" in t for t in _texts(res))
    head = world.git(repo, "rev-parse", "HEAD")
    assert world.bare_tip("github", "core-lib", "feature/new") == head
    assert world.bare_tip("gitea", "core-lib", "feature/new") == head
    assert world.git(repo, "rev-parse", "--abbrev-ref", "feature/new@{upstream}") == "origin/feature/new"
