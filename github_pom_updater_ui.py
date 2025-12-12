import os
import json
import re
from typing import List
import requests
import gradio as gr
from dotenv import load_dotenv


load_dotenv(override=True)

# ------------------------------
# Config and constants
# ------------------------------

NEW_VERSION = os.getenv("NEW_VERSION", "2.0.0")
GITHUB_API = "https://api.github.com"


GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
GITHUB_OWNER = os.getenv("GITHUB_OWNER")


def get_repositories_from_github(owner: str) -> List[str]:
    """
    Fetch all repository full names (owner/repo) for the given owner from GitHub.
    Returns:
        A list of repository full names.
    """
    repos = []
    page = 1
    per_page = 100
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json"
    }
    # Try as user, fallback to org
    while True:
        url = f"{GITHUB_API}/users/{owner}/repos?per_page={per_page}&page={page}"
        resp = requests.get(url, headers=headers)
        if resp.status_code == 404:
            url = f"{GITHUB_API}/orgs/{owner}/repos?per_page={per_page}&page={page}"
            resp = requests.get(url, headers=headers)
        if resp.status_code != 200:
            raise Exception(f"Failed to fetch repositories for {owner}: {resp.text}")
        data = resp.json()
        if not data:
            break
        for repo in data:
            repos.append(repo["full_name"])
        if len(data) < per_page:
            break
        page += 1
    return repos

if not GITHUB_OWNER:
    raise RuntimeError("Missing GITHUB_OWNER environment variable.")
REPOSITORIES = get_repositories_from_github(GITHUB_OWNER)

# ------------------------------
# Helper functions
# ------------------------------
def gh_headers():
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json"
    }


def get_pom_xml(repo: str) -> str:
    url = f"{GITHUB_API}/repos/{repo}/contents/pom.xml"
    resp = requests.get(url, headers=gh_headers())
    if resp.status_code != 200:
        raise Exception(f"Failed to fetch pom.xml for {repo}: {resp.text}")

    content = resp.json().get("content", "")
    encoding = resp.json().get("encoding", "base64")

    if encoding != "base64":
        raise Exception("Unsupported encoding for pom.xml")

    import base64
    return base64.b64decode(content).decode("utf-8")


def update_project_version_only(original_xml: str, new_version: str) -> str:
    pattern = re.compile(r"(<project[^>]*>.*?)<version>(.*?)</version>", re.DOTALL)

    def replacer(match):
        prefix = match.group(1)
        return f"{prefix}<version>{new_version}</version>"

    updated_xml, _ = pattern.subn(replacer, original_xml, count=1)
    return updated_xml


def create_branch(repo: str, branch: str = "version-update"):
    # Get default branch SHA
    url_repo = f"{GITHUB_API}/repos/{repo}"
    repo_info = requests.get(url_repo, headers=gh_headers()).json()
    default_branch = repo_info.get("default_branch", "main")

    url_ref = f"{GITHUB_API}/repos/{repo}/git/ref/heads/{default_branch}"
    ref_info = requests.get(url_ref, headers=gh_headers())
    if ref_info.status_code != 200:
        raise Exception(f"Cannot fetch branch ref: {ref_info.text}")

    base_sha = ref_info.json().get("object", {}).get("sha")

    # Create new branch
    url_create = f"{GITHUB_API}/repos/{repo}/git/refs"
    data = {
        "ref": f"refs/heads/{branch}",
        "sha": base_sha
    }
    resp = requests.post(url_create, headers=gh_headers(), json=data)

    if resp.status_code not in (200, 201, 422):  # 422 = already exists
        raise Exception(f"Failed to create branch: {resp.text}")


def push_pom(repo: str, updated_xml: str, branch: str = "version-update"):
    import base64

    # 1️⃣ Get file SHA from the *branch*, not from the default branch
    url = f"{GITHUB_API}/repos/{repo}/contents/pom.xml?ref={branch}"
    get_resp = requests.get(url, headers=gh_headers())

    if get_resp.status_code != 200:
        raise Exception(f"Failed to fetch pom.xml SHA on branch {branch}: {get_resp.text}")

    sha = get_resp.json().get("sha")

    encoded = base64.b64encode(updated_xml.encode()).decode()

    data = {
        "message": f"Update version to {NEW_VERSION}",
        "content": encoded,
        "branch": branch,
        "sha": sha
    }

    # 2️⃣ Update the file on the branch
    put_resp = requests.put(
        f"{GITHUB_API}/repos/{repo}/contents/pom.xml",
        headers=gh_headers(),
        json=data
    )

    if put_resp.status_code not in (200, 201):
        raise Exception(f"Failed to push pom.xml: {put_resp.text}")

    return "Commit successful"


def create_pull_request(repo: str, branch: str = "version-update") -> str:
    url = f"{GITHUB_API}/repos/{repo}/pulls"

    data = {
        "title": f"Version update to {NEW_VERSION}",
        "head": branch,
        "base": "master",
        "body": "Automated version update."
    }

    resp = requests.post(url, headers=gh_headers(), json=data)

    if resp.status_code not in (200, 201):
        raise Exception(f"Failed to create pull request: {resp.text}")

    pr = resp.json()
    
    return f"PR created: #{pr.get('html_url')}"


# ------------------------------
# Dependency sorting
# ------------------------------
def scan_modules(pom_xml: str) -> List[str]:
    return re.findall(r"<module>(.*?)</module>", pom_xml)


def sort_repositories(repos: List[str]) -> List[str]:
    dep_map = {}

    for repo in repos:
        try:
            pom = get_pom_xml(repo)
            modules = scan_modules(pom)
            dep_map[repo] = modules
        except Exception:
            dep_map[repo] = []

    sorted_list = []
    visited = set()

    def dfs(r):
        if r in visited:
            return
        visited.add(r)
        for m in dep_map.get(r, []):
            if m in repos:
                dfs(m)
        sorted_list.append(r)

    for r in repos:
        dfs(r)

    return sorted_list


# ------------------------------
# Pipeline
# ------------------------------
def process_repository(repo: str) -> str:
    try:
        create_branch(repo)
        pom_xml = get_pom_xml(repo)
        updated_xml = update_project_version_only(pom_xml, NEW_VERSION)
        push_pom(repo, updated_xml)
        pr_msg = create_pull_request(repo)
        return f"{repo}: {pr_msg}"
    except Exception as e:
        return f"{repo} ERROR: {str(e)}"


def run_pipeline(selected_repos: List[str]):
    if not selected_repos:
        return "No repositories selected.", ""

    sorted_repos = sort_repositories(selected_repos)
    results = []

    for r in sorted_repos:
        result = process_repository(r)
        results.append(result)

    return "".join(sorted_repos), "".join(results)

with gr.Blocks(theme="soft") as demo:

    gr.Markdown("""
    # 🚀 GitHub POM Version Updater
    Easily update POM versions across multiple repositories and automate PR creation.
    """)

    # ------------------------------
    # Repository selection
    # ------------------------------
    gr.Markdown("## 🔍 Select Repositories")

    repo_dropdown = gr.Dropdown(
        label="Repositories",
        choices=REPOSITORIES,
        multiselect=True,
        value=REPOSITORIES,  # select all by default
        info="All repositories are pre-selected."
    )

    # ------------------------------
    # Action Button
    # ------------------------------
    gr.Markdown("## ⚙️ Actions")

    run_btn = gr.Button(
        "Run Update & Create PRs",
        variant="primary"
    )

    # ------------------------------
    # Outputs
    # ------------------------------
    gr.Markdown("## 📤 Results")

    with gr.Row():
        with gr.Column():
            sorted_output = gr.Textbox(
                label="Sorted Repositories",
                lines=14,
                interactive=False
            )

        with gr.Column():
            pr_output = gr.Textbox(
                label="Pull Request Results",
                lines=14,
                interactive=False
            )

    run_btn.click(run_pipeline, inputs=[repo_dropdown], outputs=[sorted_output, pr_output])


if __name__ == "__main__":
    demo.launch()
