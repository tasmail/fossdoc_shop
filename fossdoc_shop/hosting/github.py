"""The calls of the shop to the GitHub API of the hosting repository (handover section 1b, 2, 3).

Only what the hand-over needs: start `deploy-tenant`, find a run by its name, read a run, delete a run. The HTTP is one
function (`send`) that a test replaces, so no test touches the network. An error says the HTTP status and a short
reason and nothing else: never the token, never a body of the answer, never an input of the call.
"""

import re
from datetime import datetime

REASONS = {
	0: "no answer from GitHub",
	401: "the token is rejected (401)",
	403: "the token has no right for this (403)",
	404: "the workflow or the repository is not found (404)",
	422: "the inputs are refused (422)",
}
API = "https://api.github.com"
TIMEOUT = 20
# the statuses that are a clear refusal: nothing was started and sending the same call again changes nothing
CLEAR = (401, 403, 404, 422)


class GitHubError(Exception):
	"""`status` is the HTTP status (0 when there was no answer); the text is a short reason with no value in it."""

	def __init__(self, status: int):
		self.status = status
		super().__init__(REASONS.get(status) or f"GitHub answered {status}")

	@property
	def clear(self) -> bool:
		"""A refusal that is certain: the call had no effect. Anything else (no answer, 5xx) may have had one."""
		return self.status in CLEAR


REPOSITORY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
WORKFLOW = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.ya?ml")


def valid_repository(value) -> bool:
	"""`owner/name` with no path trick: a segment does not start with a dot and has no `..` in it."""
	return isinstance(value, str) and bool(REPOSITORY.fullmatch(value)) and ".." not in value


def valid_workflow(value) -> bool:
	return isinstance(value, str) and bool(WORKFLOW.fullmatch(value)) and ".." not in value


def parse_time(value) -> datetime | None:
	"""A time of the API (`2026-11-30T12:00:00Z`) as UTC without a zone, None when it is not one."""
	try:
		return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
	except (TypeError, ValueError):
		return None


def send(method: str, url: str, headers: dict, payload=None, timeout: int = TIMEOUT):
	"""(status, body) with the body a dict or None. The default transport; a test passes its own."""
	import requests

	try:
		# the token must never follow a redirect: a 3xx is an error
		response = requests.request(
			method, url, headers=headers, json=payload, timeout=timeout, allow_redirects=False
		)
	except requests.RequestException:
		raise GitHubError(0) from None
	try:
		body = response.json() if response.content else None
	except ValueError:
		body = None
	return response.status_code, body if isinstance(body, dict) else None


class Client:
	def __init__(self, token: str, repository: str, workflow: str, transport=None):
		if not (valid_repository(repository) and valid_workflow(workflow)):
			raise GitHubError(0)  # never put a path that is not a repository and a file name into a URL
		self._token = token
		self.repository = repository
		self.workflow = workflow
		self._send = transport or send

	def _call(self, method: str, path: str, payload=None, ok=(200, 201, 202, 204)):
		headers = {
			"Authorization": "Bearer " + self._token,
			"Accept": "application/vnd.github+json",
			"X-GitHub-Api-Version": "2022-11-28",
		}
		status, body = self._send(method, f"{API}/repos/{self.repository}{path}", headers, payload)
		if status not in ok:
			raise GitHubError(status)
		return status, body

	def dispatch(self, inputs: dict, ref: str = "main"):
		"""Start the workflow. Returns (run_id, run_url) when GitHub says which run it made (status 200 with the details),
		(None, None) for a bare 204."""
		status, body = self._call(
			"POST",
			f"/actions/workflows/{self.workflow}/dispatches",
			{"ref": ref, "return_run_details": True, "inputs": inputs},
		)
		run_id = (body or {}).get("workflow_run_id")
		if status == 200 and run_id:
			return str(run_id), (body or {}).get("html_url") or self.run_page(run_id)
		return None, None

	def run_page(self, run_id) -> str:
		return f"https://github.com/{self.repository}/actions/runs/{run_id}"

	def find_run(self, name: str, since: datetime | None = None, exclude=()):
		"""The newest dispatched run whose name is `name` (the run name of the workflow), as (run_id, run_url), or None.
		With `since` (UTC) only a run created at or after it counts (a run without a readable time does not), and a run
		whose id is in `exclude` never does: the order may be sent again under the same name."""
		_, body = self._call(
			"GET", f"/actions/workflows/{self.workflow}/runs?event=workflow_dispatch&per_page=50", ok=(200,)
		)
		for run in (body or {}).get("workflow_runs") or []:
			if name not in (run.get("display_title"), run.get("name")) or not run.get("id"):
				continue
			if str(run["id"]) in {str(x) for x in exclude}:
				continue
			if since is not None:
				created = parse_time(run.get("created_at"))
				if created is None or created < since:
					continue
			return str(run["id"]), run.get("html_url") or self.run_page(run["id"])
		return None

	def get_run(self, run_id: str) -> tuple[str, str]:
		"""(status, conclusion) of a run: status queued | in_progress | completed, conclusion '' until it is completed."""
		_, body = self._call("GET", f"/actions/runs/{run_id}", ok=(200,))
		return str((body or {}).get("status") or ""), str((body or {}).get("conclusion") or "")

	def delete_run(self, run_id: str) -> None:
		"""Delete a run; a run that is not there any more is deleted."""
		try:
			self._call("DELETE", f"/actions/runs/{run_id}", ok=(204,))
		except GitHubError as error:
			if error.status != 404:
				raise
