#!/usr/bin/env python3
"""Upload a built Conda package through the Anaconda.org API."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Tuple
from urllib.parse import quote

import requests


API_URL = os.environ.get("ANACONDA_API_URL", "https://api.anaconda.org").rstrip("/")
OWNER = os.environ.get("ANACONDA_OWNER", "m_n_nik")
RETRIES = 4


def _read_info(package: Path) -> Dict[str, bytes]:
    from conda_package_streaming.package_streaming import (
        CondaComponent,
        stream_conda_component,
    )

    wanted = {
        "info/index.json",
        "info/recipe.json",
        "info/about.json",
        "info/has_prefix",
    }
    result: Dict[str, bytes] = {}
    with package.open("rb") as stream:
        component = stream_conda_component(package, stream, CondaComponent.info)
        try:
            for tar, member in component:
                if member.name in wanted:
                    extracted = tar.extractfile(member)
                    if extracted is not None:
                        result[member.name] = extracted.read()
                    wanted.discard(member.name)
                if not wanted:
                    break
        finally:
            component.close()
    return result


def _metadata(package: Path) -> Tuple[str, str, str, Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    info = _read_info(package)
    index = dict(json.loads(info["info/index.json"]))
    recipe = json.loads(info["info/recipe.json"]) if "info/recipe.json" in info else {}
    about = recipe.get("about", {})
    if not about and "info/about.json" in info:
        about = json.loads(info["info/about.json"])

    name = str(index.pop("name"))
    version = str(index.pop("version"))
    subdir = str(index.get("subdir") or "noarch")
    platform = index.get("platform")
    machine = index.get("arch")
    operating_system = {"osx": "darwin", "win": "win32"}.get(platform, platform)

    attrs: Dict[str, Any] = {
        "operatingsystem": operating_system,
        "machine": machine,
        "target-triplet": f"{machine}-any-{operating_system}",
        "has_prefix": "info/has_prefix" in info,
        "subdir": subdir,
    }
    attrs.update(index)

    dependencies = []
    for dependency in index.get("depends", index.get("requires", [])):
        parts = str(dependency).strip().split(" ", 1)
        dep_name = parts[0]
        dep_specs = []
        if len(parts) == 2 and parts[1]:
            spec = parts[1].rstrip("*")
            if spec.startswith(("=", ">", "<")):
                operator = "="
                while spec.startswith(("=", ">", "<")):
                    operator = spec[0] if operator == "=" else operator + spec[0]
                    spec = spec[1:]
                dep_specs = [[operator, spec]]
            else:
                dep_specs = [["==", spec]]
        dependencies.append({"name": dep_name, "specs": dep_specs})

    license_name = about.get("license")
    package_attrs = {
        "name": name,
        "summary": about.get("summary", ""),
        "description": about.get("description", ""),
        "license": {
            "name": license_name,
            "url": about.get("license_url"),
            "family": about.get("license_family"),
        },
        "license_url": about.get("license_url"),
        "license_family": about.get("license_family"),
        "dev_url": about.get("dev_url"),
        "doc_url": about.get("doc_url"),
        "home": about.get("home"),
        "source_git_url": about.get("source_git_url"),
        "package_types": ["conda"],
    }
    release_attrs = {
        "home_page": about.get("home"),
        "description": about.get("description", ""),
        "summary": about.get("summary", ""),
        "dev_url": about.get("dev_url"),
        "doc_url": about.get("doc_url"),
        "home": about.get("home"),
        "source_git_url": about.get("source_git_url"),
        "source_git_tag": about.get("source_git_tag"),
        "license": license_name,
        "license_url": about.get("license_url"),
        "license_family": about.get("license_family"),
    }
    file_attrs = {
        "basename": f"{subdir}/{package.name}",
        "attrs": attrs,
        "dependencies": {"depends": dependencies},
    }
    return name, version, file_attrs["basename"], package_attrs, release_attrs, file_attrs


def _request(
    session: requests.Session,
    method: str,
    path: str,
    token: str,
    *,
    json_payload: Any = None,
    expected: Iterable[int] = (200,),
) -> requests.Response:
    headers = {
        "Accept": "application/json",
        "User-Agent": "direct-anaconda-conda-uploader/1.0",
        "Authorization": f"token {token}",
    }
    last_error = "no response"
    for attempt in range(1, RETRIES + 1):
        try:
            response = session.request(
                method,
                f"{API_URL}{path}",
                headers=headers,
                json=json_payload,
                timeout=120,
            )
            if response.status_code in expected:
                return response
            last_error = f"HTTP {response.status_code}: {response.text[:500]}"
            if response.status_code < 500:
                break
        except requests.RequestException as error:
            last_error = str(error)
        if attempt < RETRIES:
            time.sleep(attempt * 5)
    raise RuntimeError(f"Anaconda API request failed for {method} {path}: {last_error}")


def _ensure_package(
    session: requests.Session,
    token: str,
    name: str,
    package_attrs: Dict[str, Any],
) -> None:
    response = _request(session, "GET", f"/package/{OWNER}/{name}", token, expected=(200, 404))
    if response.status_code == 404:
        payload = {
            "public": True,
            "publish": False,
            "public_attrs": package_attrs,
        }
        _request(session, "POST", f"/package/{OWNER}/{name}", token, json_payload=payload, expected=(200, 201))


def _ensure_release(
    session: requests.Session,
    token: str,
    name: str,
    version: str,
    release_attrs: Dict[str, Any],
) -> None:
    path = f"/release/{OWNER}/{name}/{version}"
    response = _request(session, "GET", path, token, expected=(200, 404))
    if response.status_code == 404:
        payload = {
            "requirements": [],
            "announce": None,
            "description": None,
            **release_attrs,
        }
        _request(session, "POST", path, token, json_payload=payload, expected=(200, 201))


def _upload(package: Path, token: str) -> None:
    name, version, basename, package_attrs, release_attrs, file_attrs = _metadata(package)
    session = requests.Session()
    _ensure_package(session, token, name, package_attrs)
    _ensure_release(session, token, name, version, release_attrs)

    encoded_basename = quote(basename, safe="/")
    distribution_path = f"/dist/{OWNER}/{name}/{version}/{encoded_basename}"
    existing = _request(session, "GET", distribution_path, token, expected=(200, 404))
    if existing.status_code == 200:
        print(f"{name} {version} already exists in {OWNER}; upload skipped")
        return

    sha256 = hashlib.sha256(package.read_bytes()).hexdigest()
    stage_path = f"/stage/{OWNER}/{name}/{version}/{encoded_basename}"
    stage = _request(
        session,
        "POST",
        stage_path,
        token,
        json_payload={
            "distribution_type": "conda",
            "description": release_attrs.get("description", ""),
            "attrs": file_attrs["attrs"],
            "dependencies": file_attrs["dependencies"],
            "channels": ["main"],
            "sha256": sha256,
        },
        expected=(200, 201),
    ).json()

    file_bytes = package.read_bytes()
    form_data = dict(stage["form_data"])
    form_data["Content-Length"] = str(len(file_bytes))
    form_data["Content-MD5"] = base64.b64encode(hashlib.md5(file_bytes).digest()).decode("ascii")
    upload_error = "no response"
    for attempt in range(1, RETRIES + 1):
        try:
            response = requests.post(
                stage["post_url"],
                data=form_data,
                files={"file": (package.name, file_bytes)},
                timeout=120,
            )
            if response.status_code in (200, 201, 204):
                break
            upload_error = f"HTTP {response.status_code}: {response.text[:500]}"
        except requests.RequestException as error:
            upload_error = str(error)
        if attempt == RETRIES:
            raise RuntimeError(f"Anaconda object-storage upload failed: {upload_error}")
        time.sleep(attempt * 5)

    commit_path = f"/commit/{OWNER}/{name}/{version}/{encoded_basename}"
    _request(
        session,
        "POST",
        commit_path,
        token,
        json_payload={"dist_id": stage["dist_id"]},
        expected=(200, 201),
    )
    print(f"Uploaded {name} {version} to {OWNER}/label/main")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("package", type=Path)
    args = parser.parse_args()
    token = os.environ.get("ANACONDA_API_TOKEN", "").strip()
    if not token:
        print("ANACONDA_API_TOKEN is not configured", file=sys.stderr)
        return 2
    if not args.package.is_file():
        print(f"Conda package not found: {args.package}", file=sys.stderr)
        return 2
    try:
        _upload(args.package, token)
    except Exception as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
