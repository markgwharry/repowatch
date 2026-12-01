"""Keep the secondary remotes (e.g. Gitea) and the local checkout level with the primary (GitHub).

Rules — everything is fast-forward only; nothing is ever force-pushed or merged.

  sync, per branch that exists on the primary or on any secondary:
    same commit everywhere               -> nothing to do
    a secondary is ahead of primary      -> fast-forward primary (work done there flows up),
                                            then every other secondary follows in the same run
    two secondaries are ahead of primary
    with different commits               -> flag, touch neither
    a secondary is behind primary        -> fast-forward that secondary
    branch missing on a secondary        -> create it there
    a secondary has diverged             -> flag, touch nothing on it
    branch missing on primary            -> flag (new on a secondary, or deleted on primary?)

  sync, local checkout (current branch only):
    clean and behind the new tip         -> fast-forward
    dirty                                -> flag, leave alone
    has commits the remotes don't        -> flag; `push` sends them, and only when you ask

  push, current branch only:
    remote is behind local               -> push to it (primary first, then every secondary)
    branch missing on a remote           -> create it there
    remote is ahead of / diverged from
    local                                -> flag, touch nothing
    primary refused or isn't level       -> secondaries are left alone too, so they can never
                                            end up ahead of the primary
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from . import core
from .config import Config


@dataclass
class Step:
    kind: str          # "push", "ff-local", "flag"
    text: str
    cmd: list[str] | None = None
    ok: bool | None = None   # None = planned / not run
    error: str | None = None


@dataclass
class SyncResult:
    path: str
    name: str
    steps: list[Step] = field(default_factory=list)
    skipped: str | None = None

    @property
    def actions(self) -> list[Step]:
        return [s for s in self.steps if s.kind != "flag"]

    @property
    def flags(self) -> list[Step]:
        return [s for s in self.steps if s.kind == "flag"]

    @property
    def failed(self) -> list[Step]:
        return [s for s in self.steps if s.ok is False]


def _is_ancestor(path: str, a: str, b: str) -> bool:
    return core.git(path, "merge-base", "--is-ancestor", a, b).returncode == 0


def _count(path: str, a: str, b: str) -> str:
    """How many commits b has that a doesn't."""
    return core.git(path, "rev-list", "--count", f"{a}..{b}").stdout.strip()


def _remote_refs(path: str) -> dict[str, str]:
    cp = core.git(path, "for-each-ref", "--format=%(refname:strip=2)%09%(objectname)", "refs/remotes")
    return dict(l.split("\t", 1) for l in cp.stdout.splitlines() if "\t" in l)


def _branches(refs: dict[str, str], remote: str) -> dict[str, str]:
    prefix = remote + "/"
    return {k[len(prefix):]: v for k, v in refs.items()
            if k.startswith(prefix) and k != f"{remote}/HEAD"}


def _err(cp) -> str:
    lines = [l.strip() for l in cp.stderr.splitlines() if l.strip()]
    key = [l for l in lines if l.startswith(("error:", "fatal:", "!", "remote: error"))]
    return (key or lines or ["failed"])[0]


def _run(path: str, res: SyncResult, st: Step, apply: bool, timeout: float, *pre: str) -> Step:
    """Record a step, and carry it out if this isn't a dry run."""
    if apply:
        cp = core.git(path, *pre, *st.cmd, timeout=timeout)
        st.ok = cp.returncode == 0
        if not st.ok:
            st.error = _err(cp)
    res.steps.append(st)
    return st


def branch_selected(branch: str, cfg: Config) -> bool:
    return (any(fnmatchcase(branch, pat) for pat in cfg.sync_branches)
            and not any(fnmatchcase(branch, pat) for pat in cfg.sync_exclude))


def plan_and_run(path: str, root: str, cfg: Config, apply: bool = False, fetch: bool = True) -> SyncResult:
    path = str(path)
    status = core.repo_status(path, root, cfg)
    res = SyncResult(path=path, name=status.name)
    if status.error:
        res.skipped = status.error
        return res

    primary = status.primary(cfg)
    if primary is None:
        res.skipped = "no primary remote (" + "/".join(cfg.primary_labels) + ")"
        return res

    fetch_errors = core.fetch_repo(path, cfg.fetch_timeout) if fetch else {}
    if primary.name in fetch_errors:
        res.skipped = f"{primary.label} unreachable: {fetch_errors[primary.name]}"
        return res

    refs = _remote_refs(path)
    p_br = _branches(refs, primary.name)
    new_tip = dict(p_br)  # what primary will hold after this run (if pushes succeed)

    ssh = core._ssh_override(path)

    def push(remote: str, sha: str, branch: str, text: str) -> Step:
        st = Step("push", text, ["push", remote, f"{sha}:refs/heads/{branch}"])
        return _run(path, res, st, apply, cfg.fetch_timeout * 2, *ssh)

    live: list[core.RemoteStatus] = []
    for sec in status.secondaries(cfg):
        if sec.name in fetch_errors:
            res.steps.append(Step("flag", f"{sec.label} unreachable — skipped ({fetch_errors[sec.name]})"))
        else:
            live.append(sec)
    s_br = {sec.name: _branches(refs, sec.name) for sec in live}

    for b in sorted(set(p_br).union(*s_br.values())):
        if not branch_selected(b, cfg):
            continue
        p = p_br.get(b)
        tips = {sec.name: s_br[sec.name].get(b) for sec in live}
        if p is None:
            holders = ", ".join(sec.label for sec in live if tips[sec.name])
            res.steps.append(Step("flag", f"{b}: only on {holders} — new there, or deleted on {primary.label}?"))
            continue

        # First settle what the primary should hold: a secondary with commits the primary
        # lacks flows up, provided every other such secondary agrees with it.
        target = p
        stuck: set[str] = set()
        ahead = [sec for sec in live
                 if tips[sec.name] and tips[sec.name] != p and _is_ancestor(path, p, tips[sec.name])]
        if ahead:
            lead = next((s for s in ahead
                         if all(_is_ancestor(path, tips[o.name], tips[s.name]) for o in ahead)), None)
            if lead is None:
                names = " and ".join(s.label for s in ahead)
                res.steps.append(Step("flag", f"{b}: {names} are ahead of {primary.label} with different "
                                              "commits — resolve by hand"))
                stuck = {s.name for s in ahead}
            else:
                t = tips[lead.name]
                st = push(primary.name, t, b,
                          f"{b}: {primary.label} +{_count(path, p, t)} from {lead.label} ({p[:7]}→{t[:7]})")
                if st.ok is False:
                    stuck = {s.name for s in ahead}   # primary refused: leave them as they are
                else:
                    target = new_tip[b] = t

        # Then bring every secondary up to it.
        for sec in live:
            s = tips[sec.name]
            if s == target or sec.name in stuck:
                continue
            if s is None:
                push(sec.name, target, b, f"{b}: create on {sec.label} from {primary.label} @ {target[:7]}")
            elif _is_ancestor(path, s, target):
                push(sec.name, target, b,
                     f"{b}: {sec.label} +{_count(path, s, target)} from {primary.label} ({s[:7]}→{target[:7]})")
            else:
                res.steps.append(Step("flag", f"{b}: {primary.label} and {sec.label} have diverged — resolve by hand"))

    # Local checkout: fast-forward the current branch to the (new) primary tip.
    if status.detached or not status.branch or not status.head:
        if status.detached:
            res.steps.append(Step("flag", "local: detached HEAD — left alone"))
        return res
    b = status.branch
    target = new_tip.get(b)
    if not target or target == status.head:
        pass
    elif _is_ancestor(path, status.head, target):
        if status.dirty or status.conflicts:
            res.steps.append(Step("flag", f"local {b}: behind {primary.label} but has uncommitted changes — not updated"))
        else:
            st = Step("ff-local",
                      f"local {b}: fast-forward +{_count(path, 'HEAD', target)} ({status.head[:7]}→{target[:7]})",
                      ["merge", "--ff-only", "--quiet", target])
            _run(path, res, st, apply, 60)
    elif _is_ancestor(path, target, status.head):
        n = _count(path, target, "HEAD")
        res.steps.append(Step("flag", f"local {b}: {n} commit(s) not on {primary.label} — `repowatch push` sends them"))
    else:
        res.steps.append(Step("flag", f"local {b}: diverged from {primary.label} — pull/rebase by hand"))
    return res


def plan_push(path: str, root: str, cfg: Config, apply: bool = False, fetch: bool = True,
              remotes: list[str] | None = None) -> SyncResult:
    """Push the current branch to the primary and every secondary remote that is behind it.

    `remotes` narrows the targets to those remote names or column labels, and is the only
    way to push to a remote that is neither primary nor secondary.
    """
    path = str(path)
    status = core.repo_status(path, root, cfg)
    res = SyncResult(path=path, name=status.name)
    if status.error:
        res.skipped = status.error
        return res
    if status.detached or not status.branch or not status.head:
        res.skipped = "detached HEAD" if status.detached else "no commits yet"
        return res
    b, head = status.branch, status.head

    primary = status.primary(cfg)
    if remotes:
        wanted = {r.lower() for r in remotes}
        targets = [r for r in status.remotes
                   if {r.name.lower(), r.label.lower(), r.label.split(":")[0].lower()} & wanted]
    else:
        targets = ([primary] if primary else []) + status.secondaries(cfg)
    if not targets:
        res.skipped = "no remote to push to" + (f" matching {', '.join(remotes)}" if remotes else "")
        return res
    # Primary goes first: the others only follow once it holds the same commit.
    targets.sort(key=lambda r: r is not primary)

    fetch_errors = core.fetch_repo(path, cfg.fetch_timeout, remotes=[t.name for t in targets]) if fetch else {}
    refs = _remote_refs(path)
    ssh = core._ssh_override(path)
    held_back: str | None = None   # why the primary isn't level with local, if it isn't

    for r in targets:
        lead = r is primary
        if r.name in fetch_errors:
            res.steps.append(Step("flag", f"{r.label} unreachable — skipped ({fetch_errors[r.name]})"))
            if lead:
                held_back = "is unreachable"
            continue
        tip = refs.get(f"{r.name}/{b}")
        if tip == head:
            continue
        if held_back:
            res.steps.append(Step("flag", f"{b}: not pushed to {r.label} — {primary.label} {held_back}"))
            continue
        if tip is None:
            text = f"{b}: create on {r.label} from local @ {head[:7]}"
        elif _is_ancestor(path, tip, head):
            text = f"{b}: {r.label} +{_count(path, tip, head)} from local ({tip[:7]}→{head[:7]})"
        else:
            if _is_ancestor(path, head, tip):
                why = f"is {_count(path, head, tip)} commit(s) ahead of local"
                fix = "run sync first"
            else:
                why, fix = "has diverged from local", "pull/rebase by hand"
            res.steps.append(Step("flag", f"{b}: {r.label} {why} — {fix}"))
            if lead:
                held_back = why
            continue
        cmd = ["push", r.name, f"{head}:refs/heads/{b}"]
        if lead and not status.upstream:   # a branch new to the primary starts tracking it
            cmd = ["push", "--set-upstream", r.name, f"refs/heads/{b}:refs/heads/{b}"]
        st = _run(path, res, Step("push", text, cmd), apply, cfg.fetch_timeout * 2, *ssh)
        if lead and st.ok is False:
            held_back = "refused the push"
    return res


def _each_repo(root: str, cfg: Config, names: list[str] | None, workers: int,
               fn: Callable[[str, str], SyncResult]) -> list[SyncResult]:
    root = str(Path(root).expanduser().resolve())
    repos = [str(p) for p in core.find_repos(root, cfg.depth)]
    if names:
        wanted = {n.lower() for n in names}
        repos = [p for p in repos if Path(p).name.lower() in wanted
                 or Path(p).relative_to(root).as_posix().lower() in wanted]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda p: fn(p, root), repos))


def sync_all(root: str, cfg: Config, apply: bool = False, names: list[str] | None = None,
             workers: int = 6) -> list[SyncResult]:
    return _each_repo(root, cfg, names, workers, lambda p, r: plan_and_run(p, r, cfg, apply=apply))


def push_all(root: str, cfg: Config, apply: bool = False, names: list[str] | None = None,
             remotes: list[str] | None = None, workers: int = 6) -> list[SyncResult]:
    return _each_repo(root, cfg, names, workers,
                      lambda p, r: plan_push(p, r, cfg, apply=apply, remotes=remotes))
