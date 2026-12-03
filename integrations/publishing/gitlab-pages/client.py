"""Publishing client for GitLab Pages, over plain git.

Used when `integrations.publishing.use` is "gitlab-pages". Pages live as files under `site/` on a
dedicated branch (default `pages`) of the project. That branch also carries the `.gitlab-ci.yml`
below, whose one job publishes `site/` as the Pages site on every push. A key maps to a path under
`site/` and to a URL under `baseUrl`. Conforms to `integrations/publishing/interface.py`
(PublishingClient).

The version handle is the git blob id of the file. A conditional write fetches the branch, checks the
file against `expected` / `create_only`, commits, and pushes without force. A push that loses a race
is retried from a fresh fetch, so writers of different keys never block each other, while a writer
whose condition no longer holds gets `Conflict`.

Reads come from the branch through git, not from the Pages URL, so they work whatever the site's
access control is. `verify` checks the deployed site over HTTP; `compact` squashes the branch's
history (the only "old versions" this integration keeps).
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import factory_config

SITE = "site"
CI_FILE = ".gitlab-ci.yml"
PUSH_ATTEMPTS = 5

# Identical to .gitlab-ci.yml beside this file, for the default branch name.
CI_TEMPLATE = """\
# Deploys the factory's pages. Lives on the dedicated pages branch, next to the site/ directory the
# publishing client writes. A push to that branch runs this one job, which publishes site/.
# The client seeds this file from its own copy; keep the two identical.
pages-deploy:
  stage: deploy
  image: busybox:stable
  script:
    - test -s site/index.html || echo '<!doctype html><title>Pages</title>' > site/index.html
    - echo "Publishing ${CI_PAGES_URL}"
  pages:
    publish: site
  rules:
    - if: $CI_COMMIT_BRANCH == "pages"
  # Pages deployments are separate from job artifacts; artifacts of this job are not needed after.
  artifacts:
    expire_in: 1 day
"""


class Conflict(RuntimeError):
    """A conditional write lost: the page changed since it was read (see interface.Conflict)."""


class GitError(RuntimeError):
    pass


class GitLabPagesPublishing:
    packaging = "linked"

    def __init__(self, *, remote: str, base_url: str, branch: str = "pages", work_dir: str = ""):
        self.remote = remote
        self.base_url = base_url
        self.branch = branch
        if not work_dir:
            tag = hashlib.sha256(f"{remote}\0{branch}".encode()).hexdigest()[:16]
            work_dir = os.path.join(os.path.expanduser("~/.cache/factory-pages"), tag)
        self.work = Path(work_dir).expanduser().resolve()

    @classmethod
    def from_config(cls, cfg: dict) -> "GitLabPagesPublishing":
        p = "integrations.publishing"
        return cls(remote=factory_config.get(cfg, f"{p}.remote"),
                   base_url=factory_config.get(cfg, f"{p}.baseUrl"),
                   branch=factory_config.get(cfg, f"{p}.branch", "pages", required=False) or "pages",
                   work_dir=factory_config.get(cfg, f"{p}.workDir", "", required=False))

    # ------------------------------------------------------------------ paths

    def _path(self, key: str) -> Path:
        root = (self.work / SITE).resolve()
        path = (root / key).resolve()
        if root not in path.parents:
            raise ValueError(f"key {key!r} is outside the publishing directory")
        return path

    def url(self, key: str) -> str:
        self._path(key)
        return self.base_url.rstrip("/") + "/" + key

    @staticmethod
    def _version(body: bytes) -> str:
        return hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()

    # ------------------------------------------------------------------ git

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        cmd = ["git", "-c", "user.name=factory", "-c", "user.email=factory@localhost",
               "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args]
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        proc = subprocess.run(cmd, cwd=self.work, capture_output=True, text=True, env=env)
        if check and proc.returncode:
            raise GitError(f"git {args[0]} failed: {proc.stderr.strip()}")
        return proc

    def _ci_text(self) -> str:
        return CI_TEMPLATE.replace('== "pages"', f'== "{self.branch}"')

    def _sync(self) -> bool:
        """Make the work tree match the remote branch. Returns False when the branch does not exist
        yet, leaving an orphan branch seeded with the CI file, ready for a first commit."""
        if not (self.work / ".git").exists():
            self.work.mkdir(parents=True, exist_ok=True)
            self._git("init", "-q")
            self._git("remote", "add", "origin", self.remote)
        self._git("remote", "set-url", "origin", self.remote)
        fetch = self._git("fetch", "-q", "origin", f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}",
                          check=False)
        if fetch.returncode == 0:
            self._git("checkout", "-q", "-B", self.branch, f"origin/{self.branch}")
            self._git("reset", "-q", "--hard", f"origin/{self.branch}")
            self._git("clean", "-q", "-fd")
            return True
        if "couldn't find remote ref" not in fetch.stderr:
            raise GitError(f"git fetch failed: {fetch.stderr.strip()}")
        self._git("checkout", "-q", "--orphan", self.branch, check=False)
        self._git("rm", "-rq", "--cached", "--ignore-unmatch", ".", check=False)
        for child in self.work.iterdir():
            if child.name != ".git":
                _remove(child)
        (self.work / CI_FILE).write_text(self._ci_text())
        return False

    def _commit_push(self, message: str, *, force_from: str | None = None) -> bool:
        """Commit the work tree and push. False when the push lost a race (non-fast-forward)."""
        self._git("add", "-A")
        if self._git("diff", "--cached", "--quiet", check=False).returncode == 0 and self._has_head():
            return True
        self._git("commit", "-q", "-m", message)
        if force_from:
            push = self._git("push", "-q", f"--force-with-lease=refs/heads/{self.branch}:{force_from}",
                             "origin", f"HEAD:refs/heads/{self.branch}", check=False)
        else:
            push = self._git("push", "-q", "origin", f"HEAD:refs/heads/{self.branch}", check=False)
        if push.returncode == 0:
            return True
        if any(s in push.stderr for s in ("non-fast-forward", "fetch first", "rejected", "stale info")):
            return False
        raise GitError(f"git push failed: {push.stderr.strip()}")

    def _has_head(self) -> bool:
        return self._git("rev-parse", "-q", "--verify", "HEAD", check=False).returncode == 0

    # ------------------------------------------------------------------ capabilities

    def get_page(self, key: str) -> tuple[bytes | None, str | None]:
        path = self._path(key)
        self._sync()
        if not path.is_file():
            return None, None
        body = path.read_bytes()
        return body, self._version(body)

    def put_page(self, key: str, html: bytes, *, expected: str | None = None,
                 create_only: bool = False, title: str = "", summary: str = "",
                 tags: list[str] | None = None) -> str:
        return self._put(key, html, expected=expected, create_only=create_only)

    def put_asset(self, key: str, data: bytes, content_type: str) -> str:
        self._put(key, data)
        return self.url(key)

    def _put(self, key: str, body: bytes, *, expected: str | None = None, create_only: bool = False) -> str:
        path = self._path(key)
        for _ in range(PUSH_ATTEMPTS):
            self._sync()
            current = self._version(path.read_bytes()) if path.is_file() else None
            if (expected and current != expected) or (create_only and current is not None):
                raise Conflict(f"{key} changed since it was read")
            if current != self._version(body):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
            if self._commit_push(f"publish {key}"):
                return self._version(body)
        raise Conflict(f"{key}: the {self.branch} branch kept changing; retry")

    # ------------------------------------------------------------------ cleanup and verification

    def delete_prefix(self, prefix: str) -> list[str]:
        """Remove every file whose key starts with `prefix` (a directory such as "discover/2025-01/"
        or one key). Returns the removed keys. Not part of the publishing interface: a cleanup
        step calls it deliberately."""
        if not prefix.strip("/"):
            raise ValueError("delete_prefix needs a prefix")
        root = (self.work / SITE).resolve()
        for _ in range(PUSH_ATTEMPTS):
            self._sync()
            target = self._path(prefix)
            removed: list[str] = []
            if target.is_file():
                removed = [prefix]
                target.unlink()
            elif target.is_dir():
                for f in sorted(p for p in target.rglob("*") if p.is_file()):
                    removed.append(f.relative_to(root).as_posix())
                _remove(target)
            if not removed or self._commit_push(f"remove {prefix}"):
                return removed
        raise Conflict(f"{prefix}: the {self.branch} branch kept changing; retry")

    def compact(self) -> bool:
        """Squash the branch's history into one commit with the same content, so old versions of every
        page stop accumulating. The branch is this integration's own; the force push is leased
        against the commit it read, so a concurrent writer makes it fail instead of being lost.
        Returns False when there was nothing to squash or a writer won the race."""
        if not self._sync():
            return False
        head = self._git("rev-parse", "HEAD").stdout.strip()
        if self._git("rev-list", "--count", "HEAD").stdout.strip() == "1":
            return False
        tree = self._git("rev-parse", "HEAD^{tree}").stdout.strip()
        squashed = self._git("commit-tree", tree, "-m", "compact pages history").stdout.strip()
        self._git("reset", "-q", "--soft", squashed)
        push = self._git("push", "-q", f"--force-with-lease=refs/heads/{self.branch}:{head}",
                         "origin", f"HEAD:refs/heads/{self.branch}", check=False)
        return push.returncode == 0

    def verify(self, key: str, *, expected: bytes | None = None, timeout: float = 300.0,
               interval: float = 10.0, opener=None) -> str:
        """Wait for a deploy to serve `key`. Returns "live" (HTTP 200, with `expected` as the body
        when given), "protected" (the site answers but demands a sign-in: a 401/403, or a redirect
        to one, which is how Pages Access Control shows to an anonymous reader, so the body cannot be
        compared) or "pending" after `timeout`."""
        opener = opener or urllib.request.build_opener(_NoRedirect)
        deadline = time.monotonic() + timeout
        while True:
            try:
                with opener.open(self.url(key), timeout=30) as resp:
                    if resp.status == 200 and (expected is None or resp.read() == expected):
                        return "live"
            except urllib.error.HTTPError as e:
                if e.code in (301, 302, 303, 307, 308, 401, 403):
                    return "protected"
            except OSError:
                pass
            if time.monotonic() >= deadline:
                return "pending"
            time.sleep(interval)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        for child in path.iterdir():
            _remove(child)
        path.rmdir()
    else:
        path.unlink()


def from_config(cfg: dict) -> GitLabPagesPublishing:
    return GitLabPagesPublishing.from_config(cfg)
