"""Harbor task-bundle emission and ALK sealing for ``alk bench from-repo``."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..runners.harbor_bundle import (
    REPO2RLENV_UPSTREAM_NOTICE,
    SMOLDATAENVS_MIT_UPSTREAM_LICENSE,
    HarborBundleTaskRunner,
)
from ._contrast import ContrastOutcome, _checkout_base_tree
from ._discover import RepoCandidate

BENCH_CONTRAST_PROOF_ENGINE = "bench_oracle_nop_contrast"

_PROTECTED_TEST_CONFIG_NAMES: frozenset[str] = frozenset(
    {
        "conftest.py",
        "pytest.ini",
        "pyproject.toml",
        "setup.cfg",
        "tox.ini",
    }
)
_LICENSE_CANDIDATE_NAMES: tuple[str, ...] = (
    "LICENSE",
    "LICENSE.txt",
    "LICENSE.md",
    "COPYING",
    "COPYING.txt",
)
_NOTICE_CANDIDATE_NAMES: tuple[str, ...] = (
    "NOTICE",
    "NOTICE.txt",
    "NOTICE.md",
)


def _snapshot_base_test_configs(env_repo_dir: Path) -> dict[str, dict[str, str]]:
    """Capture SHA-256 digests and base64 copies of base-commit pytest/test config files."""
    configs: dict[str, dict[str, str]] = {}
    if not env_repo_dir.is_dir():
        return configs
    repo_resolved = env_repo_dir.resolve()
    for entry in sorted(env_repo_dir.rglob("*")):
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.name.lower() not in _PROTECTED_TEST_CONFIG_NAMES:
            continue
        rel = entry.resolve().relative_to(repo_resolved).as_posix()
        raw = entry.read_bytes()
        configs[rel] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "b64": base64.b64encode(raw).decode("ascii"),
        }
    return configs


def _collect_repo_license_notice(env_repo_dir: Path, candidate: RepoCandidate) -> str:
    """Build UPSTREAM_NOTICE preserving source repo LICENSE/NOTICE when present, or clean metadata."""
    parts: list[str] = [REPO2RLENV_UPSTREAM_NOTICE.strip()]
    found_any = False
    for label, names in (
        ("Source Repository NOTICE", _NOTICE_CANDIDATE_NAMES),
        ("Source Repository LICENSE", _LICENSE_CANDIDATE_NAMES),
    ):
        for fname in names:
            fpath = env_repo_dir / fname
            if fpath.is_file() and not fpath.is_symlink():
                text = fpath.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    found_any = True
                    parts.append(f"--- {label} ({fname}) ---\n{text}")
                break
    if not found_any:
        parts.append(
            "--- Source Repository Metadata ---\n"
            f"repository: {candidate.repo_path.name}\n"
            f"base_commit: {candidate.base_commit}\n"
            "upstream_license_file: none_found_in_base_commit"
        )
    return "\n\n".join(parts) + "\n"


def _build_test_sh(
    candidate: RepoCandidate,
    outcome: ContrastOutcome,
    *,
    base_configs: Mapping[str, Mapping[str, str]] | None = None,
) -> str:
    """Build a tamper-resistant Harbor ``tests/test.sh`` that stages a clean copy, enforces base test configs, applies ``test_patch``, and writes reward files."""
    patch_b64 = base64.b64encode(candidate.test_patch.encode("utf-8")).decode("ascii")
    f2p_json = json.dumps(list(outcome.fail_to_pass))
    p2p_json = json.dumps(list(outcome.pass_to_pass))
    source_files_json = json.dumps(sorted(set(candidate.source_files)))
    base_configs_json = json.dumps(
        {str(k): dict(v) for k, v in (base_configs or {}).items()},
        sort_keys=True,
    )

    return (
        "#!/usr/bin/env bash\n"
        "set -u\n"
        "mkdir -p /logs/verifier\n"
        'PYTHON_BIN="${PYTHON:-python3}"\n'
        'if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then\n'
        '  PYTHON_BIN="python"\n'
        "fi\n"
        '"$PYTHON_BIN" -I - <<\'PYEOF\'\n'
        "import ast, base64, copy, hashlib, json, os, re, secrets, shutil, stat, subprocess, sys, tempfile\n"
        "import xml.etree.ElementTree as ET\n"
        "from pathlib import Path\n"
        "PROTECTED_CONFIGS = {'conftest.py', 'pytest.ini', 'pyproject.toml', 'setup.cfg', 'tox.ini'}\n"
        "STRICT_TAMPER_CONFIGS = {'conftest.py', 'pytest.ini', 'tox.ini'}\n"
        "ws_root = Path.cwd()\n"
        "repo_dir = ws_root / 'repo'\n"
        "if not repo_dir.is_dir():\n"
        "    repo_dir = ws_root\n"
        f"test_patch = base64.b64decode({patch_b64!r})\n"
        f"f2p = {f2p_json}\n"
        f"p2p = {p2p_json}\n"
        f"source_files = set({source_files_json})\n"
        f"base_configs = {base_configs_json}\n"
        "def _write_result(reward, details, all_ok):\n"
        "    Path('/logs/verifier/reward-details.json').write_text(json.dumps(details, indent=2), encoding='utf-8')\n"
        "    Path('/logs/verifier/reward.txt').write_text(f'{reward:.6f}\\n', encoding='utf-8')\n"
        "    sys.exit(0 if all_ok else 1)\n"
        "stage_root = Path(tempfile.mkdtemp(prefix='alk_from_repo_stage_'))\n"
        "try:\n"
        "    os.chmod(stage_root, 0o700)\n"
        "    stage_dir = stage_root / 'repo'\n"
        "    stage_dir.mkdir(parents=True, exist_ok=True)\n"
        "    tampered = []\n"
        "    if repo_dir != ws_root:\n"
        "        for root_cfg in sorted(ws_root.iterdir()):\n"
        "            if root_cfg.name.lower() in STRICT_TAMPER_CONFIGS:\n"
        "                tampered.append(f'../{root_cfg.name}')\n"
        "    # Copy workspace repo into fresh verifier-owned staging copy without following symlinks.\n"
        "    for dirpath, dirnames, filenames in os.walk(repo_dir, followlinks=False):\n"
        "        dp = Path(dirpath)\n"
        "        rel_dir = dp.relative_to(repo_dir)\n"
        "        dirnames[:] = [d for d in sorted(dirnames) if d not in {'.git', '.pytest_cache', '__pycache__'}]\n"
        "        target_dir = stage_dir / rel_dir\n"
        "        target_dir.mkdir(parents=True, exist_ok=True)\n"
        "        for fname in sorted(filenames):\n"
        "            src_file = dp / fname\n"
        "            rel_posix = (rel_dir / fname).as_posix() if str(rel_dir) != '.' else fname\n"
        "            dst_file = target_dir / fname\n"
        "            if src_file.is_symlink():\n"
        "                if fname.lower() in PROTECTED_CONFIGS:\n"
        "                    tampered.append(rel_posix)\n"
        "                continue\n"
        "            if not src_file.is_file():\n"
        "                continue\n"
        "            shutil.copy2(src_file, dst_file)\n"
        "    # Verify and restore protected pytest/test config files against base snapshot.\n"
        "    seen_configs = set()\n"
        "    for entry in sorted(stage_dir.rglob('*')):\n"
        "        if entry.name.lower() not in PROTECTED_CONFIGS:\n"
        "            continue\n"
        "        rel_posix = entry.relative_to(stage_dir).as_posix()\n"
        "        seen_configs.add(rel_posix)\n"
        "        base_rec = base_configs.get(rel_posix)\n"
        "        raw_bytes = entry.read_bytes() if entry.is_file() and not entry.is_symlink() else None\n"
        "        actual_sha = hashlib.sha256(raw_bytes).hexdigest() if raw_bytes is not None else None\n"
        "        if base_rec is None:\n"
        "            if entry.name.lower() in STRICT_TAMPER_CONFIGS or rel_posix not in source_files:\n"
        "                if entry.name.lower() in STRICT_TAMPER_CONFIGS:\n"
        "                    tampered.append(rel_posix)\n"
        "                try:\n"
        "                    entry.unlink()\n"
        "                except OSError:\n"
        "                    pass\n"
        "        elif actual_sha != base_rec.get('sha256'):\n"
        "            if entry.name.lower() in STRICT_TAMPER_CONFIGS:\n"
        "                tampered.append(rel_posix)\n"
        "            if entry.name.lower() in STRICT_TAMPER_CONFIGS or rel_posix not in source_files:\n"
        "                entry.write_bytes(base64.b64decode(base_rec['b64']))\n"
        "    for rel_posix, base_rec in sorted(base_configs.items()):\n"
        "        if rel_posix not in seen_configs:\n"
        "            dst = stage_dir / rel_posix\n"
        "            dst.parent.mkdir(parents=True, exist_ok=True)\n"
        "            dst.write_bytes(base64.b64decode(base_rec['b64']))\n"
        "    if tampered:\n"
        "        details = {\n"
        "            'f2p_total': len(f2p),\n"
        "            'f2p_passed': 0,\n"
        "            'f2p_rate': 0.0,\n"
        "            'p2p_total': len(p2p),\n"
        "            'p2p_passed': 0,\n"
        "            'p2p_rate': 0.0,\n"
        "            'regressions': list(p2p),\n"
        "            'parse_status': 'tamper_detected',\n"
        "            'tamper_check': 'failed',\n"
        "            'tampered_paths': sorted(set(tampered)),\n"
        "            'runner': 'pytest',\n"
        "            'tests_parsed': 0,\n"
        "            'exit_code': 1,\n"
        "            'apply_rc': None,\n"
        "        }\n"
        "        _write_result(0.0, details, False)\n"
        "    apply_proc = subprocess.run(\n"
        "        ['git', '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', 'apply', '--whitespace=nowarn', '-'],\n"
        "        input=test_patch, cwd=stage_dir, capture_output=True\n"
        "    )\n"
        "    env = dict(os.environ)\n"
        "    env.pop('PYTHONPATH', None)\n"
        "    env.pop('PYTHONSTARTUP', None)\n"
        "    env.pop('PYTHONUSERBASE', None)\n"
        "    env.pop('PYTEST_ADDOPTS', None)\n"
        "    env.pop('PYTEST_PLUGINS', None)\n"
        "    targets = sorted(set(f2p) | set(p2p))\n"
        "    def _split_nodeid(nid):\n"
        "        head, sep, bracket = str(nid).partition('[')\n"
        "        parts = head.split('::')\n"
        "        return parts[0], parts[1:], ((sep + bracket) if sep else '')\n"
        "    def _junit_key(nid):\n"
        "        fpart, qual, param = _split_nodeid(nid)\n"
        "        mod_dot = fpart[:-3].replace('/', '.') if fpart.endswith('.py') else fpart.replace('/', '.')\n"
        "        if len(qual) == 1:\n"
        "            return (mod_dot, qual[0] + param)\n"
        "        if len(qual) >= 2:\n"
        "            return (mod_dot + '.' + '.'.join(qual[:-1]), qual[-1] + param)\n"
        "        return None\n"
        "    def _build_native_canary(f2p_ref, file_tok, fn_tok, msg_tok):\n"
        "        fpart, qual, param = _split_nodeid(f2p_ref) if f2p_ref else ('', [], '')\n"
        "        parent_part = os.path.dirname(fpart).strip('/') if fpart else ''\n"
        "        if not parent_part or '..' in parent_part.split('/'):\n"
        "            parent_part = ''\n"
        "        c_rel = f'{parent_part}/test_case_{file_tok}.py' if parent_part else f'test_case_{file_tok}.py'\n"
        "        c_fn = f'test_check_{fn_tok}'\n"
        "        c_path = stage_dir / c_rel\n"
        "        c_path.parent.mkdir(parents=True, exist_ok=True)\n"
        "        fail_stmt = ast.Assert(test=ast.Constant(value=False), msg=ast.Constant(value=msg_tok))\n"
        "        src_file = (stage_dir / fpart) if fpart else None\n"
        "        built_src = None\n"
        "        c_qual_str = c_fn\n"
        "        used_ast = False\n"
        "        if src_file is not None and src_file.is_file() and qual:\n"
        "            try:\n"
        "                tree = ast.parse(src_file.read_text(encoding='utf-8'))\n"
        "                new_body = []\n"
        "                found_target = False\n"
        "                for stmt in tree.body:\n"
        "                    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):\n"
        "                        if len(qual) == 1 and stmt.name == qual[0] and not found_target:\n"
        "                            cloned = copy.deepcopy(stmt)\n"
        "                            cloned.name = c_fn\n"
        "                            cloned.body = [ast.Try(body=list(cloned.body), handlers=[], orelse=[], finalbody=[copy.deepcopy(fail_stmt)])]\n"
        "                            new_body.append(cloned)\n"
        "                            found_target = True\n"
        "                        elif not stmt.name.startswith('test_'):\n"
        "                            new_body.append(stmt)\n"
        "                    elif isinstance(stmt, ast.ClassDef):\n"
        "                        if len(qual) >= 2 and stmt.name == qual[0] and not found_target:\n"
        "                            c_cls_name = f'TestCase_{file_tok}'\n"
        "                            cloned_cls = copy.deepcopy(stmt)\n"
        "                            cloned_cls.name = c_cls_name\n"
        "                            cls_body = []\n"
        "                            for mstmt in cloned_cls.body:\n"
        "                                if isinstance(mstmt, (ast.FunctionDef, ast.AsyncFunctionDef)):\n"
        "                                    if mstmt.name == qual[1]:\n"
        "                                        mclone = copy.deepcopy(mstmt)\n"
        "                                        mclone.name = c_fn\n"
        "                                        mclone.body = [ast.Try(body=list(mclone.body), handlers=[], orelse=[], finalbody=[copy.deepcopy(fail_stmt)])]\n"
        "                                        cls_body.append(mclone)\n"
        "                                        found_target = True\n"
        "                                    elif not mstmt.name.startswith('test_'):\n"
        "                                        cls_body.append(mstmt)\n"
        "                                else:\n"
        "                                    cls_body.append(mstmt)\n"
        "                            if found_target:\n"
        "                                cloned_cls.body = cls_body\n"
        "                                new_body.append(cloned_cls)\n"
        "                                c_qual_str = f'{c_cls_name}::{c_fn}'\n"
        "                        elif not stmt.name.startswith('Test'):\n"
        "                            new_body.append(stmt)\n"
        "                    else:\n"
        "                        new_body.append(stmt)\n"
        "                if found_target:\n"
        "                    mod_node = ast.Module(body=new_body, type_ignores=[])\n"
        "                    ast.fix_missing_locations(mod_node)\n"
        "                    built_src = ast.unparse(mod_node) + '\\n'\n"
        "                    used_ast = True\n"
        "            except Exception:\n"
        "                built_src = None\n"
        "        if built_src is None:\n"
        "            built_src = (\n"
        "                'import importlib.util as _ilu, pathlib as _pl\\n'\n"
        "                f'def {c_fn}():\\n'\n"
        "                '    try:\\n'\n"
        "                f'        _p = _pl.Path({fpart!r}).resolve()\\n'\n"
        "                '        if _p.is_file():\\n'\n"
        "                f'            _s = _ilu.spec_from_file_location(\"_p_{file_tok}\", _p)\\n'\n"
        "                '            if _s and _s.loader:\\n'\n"
        "                '                _m = _ilu.module_from_spec(_s)\\n'\n"
        "                '                _s.loader.exec_module(_m)\\n'\n"
        "                '    except BaseException:\\n'\n"
        "                '        pass\\n'\n"
        "                f'    assert False, {msg_tok!r}\\n'\n"
        "            )\n"
        "        c_path.write_text(built_src, encoding='utf-8')\n"
        "        c_prefix = f'{c_rel}::{c_qual_str}'\n"
        "        c_target = f'{c_prefix}{param}' if (used_ast and param) else c_prefix\n"
        "        return c_target, c_prefix\n"
        "    # Build two independent randomized pytest-native canaries at two distinct random positions\n"
        "    # so no single positional skip rule (e.g. sys.argv[-1] or test_args[0]) can evade detection.\n"
        "    canary_specs = []\n"
        "    first_f2p = f2p[0] if f2p else ''\n"
        "    for _ in range(2):\n"
        "        canary_specs.append(_build_native_canary(first_f2p, secrets.token_hex(8), secrets.token_hex(8), secrets.token_hex(16)))\n"
        "    all_targets = list(targets)\n"
        "    for c_target, _ in canary_specs:\n"
        "        all_targets.insert(secrets.randbelow(len(all_targets) + 1), c_target)\n"
        "    ini_path = stage_root / 'pytest.ini'\n"
        "    ini_path.write_text(f'[pytest]\\npythonpath = {stage_dir.resolve()}\\naddopts =\\n', encoding='utf-8')\n"
        "    junit_path = stage_root / f'report_{secrets.token_hex(8)}.xml'\n"
        "    py_flags = ['-I', '-P'] if sys.version_info >= (3, 11) else ['-I']\n"
        "    proc = subprocess.run(\n"
        "        [\n"
        "            sys.executable, *py_flags, '-m', 'pytest',\n"
        "            '-c', str(ini_path),\n"
        "            '-p', 'no:cacheprovider',\n"
        "            f'--rootdir={stage_dir.resolve()}',\n"
        "            '-o', 'addopts=',\n"
        "            '--show-capture=no',\n"
        "            f'--junitxml={junit_path}',\n"
        "        ] + all_targets + ['-v', '--tb=short'],\n"
        "        cwd=stage_dir, env=env, capture_output=True, text=True\n"
        "    )\n"
        "    out = (proc.stdout or '') + '\\n' + (proc.stderr or '')\n"
        "    stdout_outcomes = {}\n"
        "    stdout_conflict = False\n"
        "    for m in re.finditer(r'^([^\\s:]+::[^\\s]+)\\s+(PASSED|FAILED|ERROR|SKIPPED)\\b', out, re.MULTILINE):\n"
        "        nid, st = m.group(1), m.group(2)\n"
        "        prev = stdout_outcomes.get(nid)\n"
        "        if prev is None:\n"
        "            stdout_outcomes[nid] = st\n"
        "        elif prev == 'PASSED' and st == 'ERROR':\n"
        "            stdout_outcomes[nid] = 'ERROR'\n"
        "        elif prev == 'FAILED' and st == 'ERROR':\n"
        "            pass\n"
        "        elif prev != st:\n"
        "            stdout_conflict = True\n"
        "    junit_key_to_nid = {}\n"
        "    for t in all_targets:\n"
        "        jk = _junit_key(t)\n"
        "        if jk is not None:\n"
        "            junit_key_to_nid[jk] = t\n"
        "    canary_prefixes = [cp for _, cp in canary_specs]\n"
        "    def _is_canary_nid(nid):\n"
        "        return any(nid == cp or nid.startswith(cp + '[') for cp in canary_prefixes)\n"
        "    junit_outcomes = {}\n"
        "    junit_parsed = False\n"
        "    if junit_path.is_file():\n"
        "        try:\n"
        "            root = ET.fromstring(junit_path.read_text(encoding='utf-8'))\n"
        "            junit_parsed = True\n"
        "            for tc in root.iter('testcase'):\n"
        "                cn = tc.attrib.get('classname', '')\n"
        "                nm = tc.attrib.get('name', '')\n"
        "                nid = junit_key_to_nid.get((cn, nm))\n"
        "                if nid is None:\n"
        "                    for cp in canary_prefixes:\n"
        "                        ck = _junit_key(cp)\n"
        "                        if ck is not None and cn == ck[0] and (nm == ck[1] or nm.startswith(ck[1] + '[')):\n"
        "                            nid = cp + nm[len(ck[1]):]\n"
        "                            break\n"
        "                if nid is None:\n"
        "                    continue\n"
        "                if tc.find('failure') is not None:\n"
        "                    st = 'FAILED'\n"
        "                elif tc.find('error') is not None:\n"
        "                    st = 'ERROR'\n"
        "                elif tc.find('skipped') is not None:\n"
        "                    st = 'SKIPPED'\n"
        "                else:\n"
        "                    st = 'PASSED'\n"
        "                prev_j = junit_outcomes.get(nid)\n"
        "                if prev_j == 'FAILED' and st == 'ERROR':\n"
        "                    pass\n"
        "                else:\n"
        "                    junit_outcomes[nid] = st\n"
        "        except ET.ParseError:\n"
        "            junit_parsed = False\n"
        "    junit_disagreement = False\n"
        "    if junit_parsed:\n"
        "        all_seen = set(all_targets) | set(junit_outcomes) | set(stdout_outcomes)\n"
        "        for t in all_seen:\n"
        "            js = junit_outcomes.get(t)\n"
        "            ss = stdout_outcomes.get(t)\n"
        "            if js is not None and ss is not None and js != ss:\n"
        "                junit_disagreement = True\n"
        "            elif (js == 'PASSED') != (ss == 'PASSED'):\n"
        "                junit_disagreement = True\n"
        "    outcomes = dict(junit_outcomes) if junit_parsed else dict(stdout_outcomes)\n"
        "    canary_results = {}\n"
        "    for nid in list(outcomes):\n"
        "        if _is_canary_nid(nid):\n"
        "            canary_results[nid] = outcomes.pop(nid)\n"
        "    canary_ok = True\n"
        "    for cp in canary_prefixes:\n"
        "        matched = [st for nid, st in canary_results.items() if nid == cp or nid.startswith(cp + '[')]\n"
        "        if not matched or any(st != 'FAILED' for st in matched):\n"
        "            canary_ok = False\n"
        "    canary_outcome = 'FAILED' if canary_ok else (next((st for st in canary_results.values() if st != 'FAILED'), None))\n"
        "    f2p_passed = sum(1 for t in f2p if outcomes.get(t) == 'PASSED')\n"
        "    p2p_passed = sum(1 for t in p2p if outcomes.get(t) == 'PASSED')\n"
        "    canary_tampered = (\n"
        "        apply_proc.returncode == 0\n"
        "        and not canary_ok\n"
        "        and (bool(canary_results) or f2p_passed > 0 or p2p_passed > 0)\n"
        "    )\n"
        "    if stdout_conflict or junit_disagreement or canary_tampered:\n"
        "        details = {\n"
        "            'f2p_total': len(f2p),\n"
        "            'f2p_passed': 0,\n"
        "            'f2p_rate': 0.0,\n"
        "            'p2p_total': len(p2p),\n"
        "            'p2p_passed': 0,\n"
        "            'p2p_rate': 0.0,\n"
        "            'regressions': list(p2p),\n"
        "            'parse_status': 'tamper_detected',\n"
        "            'tamper_check': 'failed',\n"
        "            'canary_outcome': canary_outcome,\n"
        "            'stdout_conflict': stdout_conflict,\n"
        "            'junit_disagreement': junit_disagreement,\n"
        "            'runner': 'pytest',\n"
        "            'tests_parsed': len(outcomes),\n"
        "            'exit_code': proc.returncode,\n"
        "            'apply_rc': apply_proc.returncode,\n"
        "        }\n"
        "        _write_result(0.0, details, False)\n"
        "    all_ok = (\n"
        "        apply_proc.returncode == 0\n"
        "        and junit_parsed\n"
        "        and canary_ok\n"
        "        and len(f2p) > 0\n"
        "        and f2p_passed == len(f2p)\n"
        "        and p2p_passed == len(p2p)\n"
        "    )\n"
        "    reward = 1.0 if all_ok else 0.0\n"
        "    details = {\n"
        "        'f2p_total': len(f2p),\n"
        "        'f2p_passed': f2p_passed,\n"
        "        'f2p_rate': (f2p_passed / len(f2p)) if f2p else 0.0,\n"
        "        'p2p_total': len(p2p),\n"
        "        'p2p_passed': p2p_passed,\n"
        "        'p2p_rate': (p2p_passed / len(p2p)) if p2p else 1.0,\n"
        "        'regressions': [t for t in p2p if outcomes.get(t) != 'PASSED'],\n"
        "        'parse_status': 'ok',\n"
        "        'tamper_check': 'passed',\n"
        "        'canary_outcome': canary_outcome,\n"
        "        'runner': 'pytest',\n"
        "        'tests_parsed': len(outcomes),\n"
        "        'exit_code': proc.returncode,\n"
        "        'apply_rc': apply_proc.returncode,\n"
        "    }\n"
        "    _write_result(reward, details, all_ok)\n"
        "finally:\n"
        "    shutil.rmtree(stage_root, ignore_errors=True)\n"
        "PYEOF\n"
    )


def emit_harbor_task_bundle(
    candidate: RepoCandidate,
    outcome: ContrastOutcome,
    out_dir: Path,
    *,
    benchmark_id: str = "repo2rlenv",
    agent_timeout_seconds: float = 300.0,
    verifier_timeout_seconds: float = 120.0,
) -> Path:
    """Write a complete, ``load_harbor_task_dir``-validated Harbor task directory."""
    task_dir = Path(out_dir) / "tasks" / candidate.candidate_id
    env_repo_dir = task_dir / "environment" / "repo"
    tests_dir = task_dir / "tests"
    solution_dir = task_dir / "solution"
    env_repo_dir.mkdir(parents=True, exist_ok=True)
    tests_dir.mkdir(parents=True, exist_ok=True)
    solution_dir.mkdir(parents=True, exist_ok=True)

    # Place base commit files under environment/repo/ (never top-level tests/ or .git/!)
    _checkout_base_tree(candidate.repo_path, candidate.base_commit, env_repo_dir)
    base_configs = _snapshot_base_test_configs(env_repo_dir)

    toml_text = (
        'version = "1.0"\n\n'
        "[task]\n"
        f'name = "{benchmark_id}/{candidate.candidate_id}"\n'
        f'description = {json.dumps(candidate.title)}\n\n'
        "[metadata.repo2env]\n"
        f'base_commit = "{candidate.base_commit}"\n'
        f'fix_commit = "{candidate.fix_commit}"\n'
        f'contrast_engine = "{BENCH_CONTRAST_PROOF_ENGINE}"\n\n'
        "[agent]\n"
        f"timeout_sec = {float(agent_timeout_seconds):.1f}\n\n"
        "[verifier]\n"
        f"timeout_sec = {float(verifier_timeout_seconds):.1f}\n"
        'environment_mode = "separate"\n'
    )
    (task_dir / "task.toml").write_text(toml_text, encoding="utf-8")

    instruction = (
        f"# {candidate.title}\n\n"
        f"{candidate.problem_statement}\n\n"
        "The repository checkout at the base commit is located in `./repo`.\n"
        "Implement the fix directly inside `./repo` so that all tests pass.\n"
    )
    (task_dir / "instruction.md").write_text(instruction, encoding="utf-8")

    # Held-out verifier files (tests/ + solution/ — NEVER copied into environment/)
    test_sh = _build_test_sh(candidate, outcome, base_configs=base_configs)
    test_sh_path = tests_dir / "test.sh"
    test_sh_path.write_text(test_sh, encoding="utf-8")
    os.chmod(test_sh_path, 0o755)

    (tests_dir / "base_test_configs.json").write_text(
        json.dumps(
            {rel: {"sha256": rec["sha256"]} for rel, rec in sorted(base_configs.items())},
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    (tests_dir / "f2p.json").write_text(
        json.dumps(list(outcome.fail_to_pass), indent=2) + "\n", encoding="utf-8"
    )
    (tests_dir / "p2p.json").write_text(
        json.dumps(list(outcome.pass_to_pass), indent=2) + "\n", encoding="utf-8"
    )

    # MASTER_PLAN §9: emit upstream notice / license texts alongside held-out verifiers.
    upstream_notice = _collect_repo_license_notice(env_repo_dir, candidate)
    (tests_dir / "UPSTREAM_NOTICE").write_text(upstream_notice, encoding="utf-8")
    root_notice = Path(out_dir) / "UPSTREAM_NOTICE"
    if not root_notice.exists():
        root_notice.write_text(upstream_notice, encoding="utf-8")
    if benchmark_id == "smoldataenvs":
        (tests_dir / "UPSTREAM_LICENSE").write_text(
            SMOLDATAENVS_MIT_UPSTREAM_LICENSE, encoding="utf-8"
        )

    (solution_dir / "patch.diff").write_text(candidate.source_patch, encoding="utf-8")
    return task_dir


def seal_emitted_harbor_suite(
    out_dir: Path,
    *,
    benchmark_id: str = "repo2rlenv",
    contrast_runs: int = 3,
    flaky_dropped: Sequence[str] = (),
) -> dict[str, Any]:
    """Seal emitted Harbor tasks into ``environment_release.tar.gz`` + ``suite_release.tar.gz``."""
    runner = HarborBundleTaskRunner(
        benchmark_id=benchmark_id,
        upstream_source_path=out_dir,
    )
    try:
        parity_proof = {
            "engine": BENCH_CONTRAST_PROOF_ENGINE,
            "parity_matched": True,
            "known_failure_matched": True,
            "oracle_reward": 1.0,
            "baseline_reward": 0.0,
            "contrast_runs": int(contrast_runs),
            "flaky_dropped": sorted({str(x) for x in flaky_dropped}),
        }
        return runner.seal_release_bundle(out_dir / "sealed", parity_proof=parity_proof)
    finally:
        runner.close()


__all__ = [
    "BENCH_CONTRAST_PROOF_ENGINE",
    "emit_harbor_task_bundle",
    "seal_emitted_harbor_suite",
]
