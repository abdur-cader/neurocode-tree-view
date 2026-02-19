import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv, find_dotenv
from tree_sitter_languages import get_language, get_parser
from openai import OpenAI

load_dotenv(find_dotenv(), override=False)

OPENAI_MODEL = os.getenv("OPENAI_MODEL") or "gpt-5-nano"

SUPPORTED_EXTENSIONS = {
    ".py": "python", ".js": "javascript", ".ts": "typescript",
    ".tsx": "tsx", ".jsx": "tsx", ".css": "css", ".c": "c", ".h": "c",
    ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp", ".sql": "sql",
    ".html": "html", ".htm": "html",
}

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class TreeNode:
    name: str
    type: str
    path: str
    description: str = ""
    details: str = ""
    children: List["TreeNode"] = field(default_factory=list)
    language: Optional[str] = None
    usages: List[str] = field(default_factory=list)
    line_start: Optional[int] = None
    line_end: Optional[int] = None
    purpose: str = ""
    logic_flow: List[str] = field(default_factory=list)
    dependencies: List[str] = field(default_factory=list)
    api_calls: List[str] = field(default_factory=list)
    code_sample: str = ""
    explanation: str = ""

    def to_dict(self) -> Dict:
        def _cap(s: str, limit: int = 600) -> str:
            return s if len(s) <= limit else s[:limit] + "..."

        d: Dict[str, Any] = {
            "name": self.name,
            "type": self.type,
            "path": self.path,
            "description": _cap(self.description, 400),
            "details": _cap(self.details, 400),
            "language": self.language,
            "children": [c.to_dict() for c in self.children],
        }
        if self.usages:
            d["usages"] = self.usages[:10]
        if self.line_start is not None:
            d["line_start"] = self.line_start
        if self.line_end is not None:
            d["line_end"] = self.line_end
        d["purpose"] = _cap(self.purpose, 400) if self.purpose else self.description
        d["explanation"] = _cap(self.explanation, 600) if self.explanation else ""
        if self.logic_flow:
            d["logic_flow"] = [_cap(s, 200) for s in self.logic_flow[:10]]
        if self.dependencies:
            d["dependencies"] = self.dependencies[:15]
        if self.api_calls:
            d["api_calls"] = self.api_calls[:10]
        if self.code_sample:
            cs = self.code_sample
            if len(cs) > 1500:
                cs = cs[:1500] + "\n// ... (truncated)"
            d["code_sample"] = cs
        return d

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run(cmd: List[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, check=False)


def clone_repo(url: str, dest_root: Path) -> Path:
    dest_root.mkdir(parents=True, exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="repo_", dir=dest_root)
    print(f"[clone] Cloning {url} into {tmp_dir}")
    proc = _run(["git", "clone", "--depth", "1", url, tmp_dir])
    if proc.returncode != 0:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError(f"git clone failed: {proc.stderr.strip()}")
    return Path(tmp_dir)


SKIP_DIRS = {
    "node_modules", ".next", "dist", "build", ".git", "__pycache__",
    ".venv", "venv", "env", ".env", ".tox", "vendor", "coverage",
    ".cache", ".output", ".nuxt", ".svelte-kit", "out",
}

def iter_source_files(root: Path) -> List[Path]:
    results = []
    for p in root.rglob("*"):
        if any(part in SKIP_DIRS for part in p.relative_to(root).parts):
            continue
        if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS:
            name_lower = p.name.lower()
            if name_lower.endswith((".min.js", ".min.css", ".bundle.js")):
                continue
            if name_lower in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml"):
                continue
            results.append(p)
    return results


def _relposix(repo_root: Path, p: Path) -> str:
    try:
        return p.relative_to(repo_root).as_posix()
    except Exception:
        return str(p)


def _parse_llm_json(raw: str) -> Any:
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("Empty content")
    fb = raw.find("{")
    fb2 = raw.find("[")
    cands = [x for x in (fb, fb2) if x != -1]
    start = min(cands) if cands else 0
    txt = raw[start:]
    txt = "".join(ch for ch in txt if ch >= " " or ch in "\n\r\t")
    lb = txt.rfind("}")
    lb2 = txt.rfind("]")
    end = max(lb, lb2)
    if end != -1:
        txt = txt[:end + 1]

    # First try strict parse
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        pass

    # Fix common LLM JSON issues: unescaped control chars, trailing commas,
    # single quotes, unescaped newlines inside strings.
    fixed = txt
    # Remove trailing commas before } or ]
    fixed = re.sub(r',\s*([}\]])', r'\1', fixed)
    try:
        return json.loads(fixed)
    except json.JSONDecodeError:
        pass

    # Aggressive: try to fix unescaped quotes inside string values.
    # Strategy: find string values and re-escape internal quotes.
    def _fix_string_values(s: str) -> str:
        out = []
        i = 0
        while i < len(s):
            if s[i] == '"':
                # Start of a JSON string — find the real end
                out.append('"')
                i += 1
                while i < len(s):
                    ch = s[i]
                    if ch == '\\' and i + 1 < len(s):
                        out.append(ch)
                        out.append(s[i + 1])
                        i += 2
                        continue
                    if ch == '"':
                        # Is this the real end of the string?
                        # Look ahead: if next non-ws char is : , } ] then yes
                        rest = s[i + 1:].lstrip()
                        if not rest or rest[0] in ':,}]':
                            out.append('"')
                            i += 1
                            break
                        else:
                            out.append('\\"')
                            i += 1
                            continue
                    if ch == '\n':
                        out.append('\\n')
                        i += 1
                        continue
                    out.append(ch)
                    i += 1
            else:
                out.append(s[i])
                i += 1
        return "".join(out)

    fixed2 = _fix_string_values(fixed)
    try:
        return json.loads(fixed2)
    except json.JSONDecodeError:
        pass

    # Last resort: strip everything after the last valid close and retry
    for trim_end in range(len(txt), 0, -1):
        candidate = txt[:trim_end]
        if candidate.rstrip()[-1:] in ('}', ']'):
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue

    raise ValueError(f"Could not parse LLM JSON (len={len(txt)}): {txt[:200]!r}...")


def _read_first_file(root: Path, names: List[str], max_chars: int = 6000) -> str:
    for n in names:
        p = root / n
        if p.exists() and p.is_file():
            try:
                return p.read_text(encoding="utf-8", errors="ignore")[:max_chars]
            except Exception:
                continue
    return ""


def _safe_openai_call(client: OpenAI, model: str, prompt: str,
                      max_tokens: int = 4000, retries: int = 3) -> str:
    for attempt in range(1, retries + 1):
        try:
            resp = client.responses.create(
                model=model, input=prompt,
                max_output_tokens=max_tokens,
                reasoning={"effort": "low"},
            )
            txt = (getattr(resp, "output_text", "") or "").strip()
            if txt:
                return txt
            raise ValueError("Empty output_text from model")
        except Exception as e:
            msg = str(e)
            if attempt < retries and any(k in msg.lower() for k in ("rate limit", "retry in", "please try")):
                wait = 10.0
                m = re.search(r"retry in ([0-9.]+)s", msg)
                if m:
                    try:
                        wait = float(m.group(1))
                    except ValueError:
                        pass
                print(f"[warn] Rate limit; sleeping {wait:.1f}s (attempt {attempt}/{retries})")
                time.sleep(wait)
                continue
            if attempt == retries:
                raise
    return ""

# ---------------------------------------------------------------------------
# Tree-sitter parsing: richer extraction with line numbers + imports
# ---------------------------------------------------------------------------

def parse_file_rich(abs_path: Path, language_id: str, rel_path: str):
    """Return (symbols: List[TreeNode], imports: List[str], file_source: str)."""
    try:
        parser = get_parser(language_id)
    except Exception:
        return [], [], ""

    try:
        source_bytes = abs_path.read_bytes()
    except Exception:
        return [], [], ""

    source_text = source_bytes.decode("utf-8", errors="ignore")
    tree = parser.parse(source_bytes)
    root = tree.root_node

    symbols: List[TreeNode] = []
    imports: List[str] = []

    def _ident(node):
        for ch in node.children:
            if ch.type in ("identifier", "type_identifier", "function_declarator", "name",
                           "property_identifier"):
                return source_bytes[ch.start_byte:ch.end_byte].decode("utf-8", "ignore")
        return ""

    def _snippet(node, max_lines=12, max_chars=1500):
        start = node.start_point[0]
        end = node.end_point[0]
        lines = source_text.splitlines()[start:end + 1]
        if len(lines) > max_lines:
            lines = lines[:max_lines] + ["  // ... (truncated)"]
        result = "\n".join(lines)
        if len(result) > max_chars:
            result = result[:max_chars] + "\n// ... (truncated)"
        return result

    IMPORT_TYPES = {
        "import_statement", "import_from_statement", "import_declaration",
        "preproc_include", "include_statement",
    }

    FUNC_TYPES = {
        "function_definition", "method_definition", "function_declaration",
        "arrow_function", "lexical_declaration",
    }

    CLASS_TYPES = {"class_definition", "class_declaration"}

    for child in root.children:
        t = child.type
        if t in IMPORT_TYPES:
            imp_text = source_bytes[child.start_byte:child.end_byte].decode("utf-8", "ignore").strip()
            imports.append(imp_text)
        elif t in FUNC_TYPES:
            name = _ident(child) or "(anonymous)"
            symbols.append(TreeNode(
                name=name, type="function", path=rel_path, language=language_id,
                line_start=child.start_point[0] + 1,
                line_end=child.end_point[0] + 1,
                code_sample=_snippet(child),
            ))
        elif t in CLASS_TYPES:
            name = _ident(child) or "(class)"
            symbols.append(TreeNode(
                name=name, type="class", path=rel_path, language=language_id,
                line_start=child.start_point[0] + 1,
                line_end=child.end_point[0] + 1,
                code_sample=_snippet(child),
            ))
        elif t == "export_statement":
            for sub in child.children:
                st = sub.type
                if st in FUNC_TYPES:
                    name = _ident(sub) or "(anonymous)"
                    symbols.append(TreeNode(
                        name=name, type="function", path=rel_path, language=language_id,
                        line_start=sub.start_point[0] + 1,
                        line_end=sub.end_point[0] + 1,
                        code_sample=_snippet(sub),
                    ))
                elif st in CLASS_TYPES:
                    name = _ident(sub) or "(class)"
                    symbols.append(TreeNode(
                        name=name, type="class", path=rel_path, language=language_id,
                        line_start=sub.start_point[0] + 1,
                        line_end=sub.end_point[0] + 1,
                        code_sample=_snippet(sub),
                    ))

    return symbols, imports, source_text

# ---------------------------------------------------------------------------
# Build the raw code tree (files + symbols)
# ---------------------------------------------------------------------------

def build_code_tree(repo_root: Path, files: List[Path]):
    """Return (root_node, file_sources: Dict[relpath, source_text])."""
    root_node = TreeNode(name=repo_root.name, type="folder", path=".")
    folder_nodes: Dict[Path, TreeNode] = {repo_root: root_node}
    file_sources: Dict[str, str] = {}
    all_file_info: Dict[str, Dict] = {}

    for fpath in files:
        rel = fpath.relative_to(repo_root)
        rel_posix = rel.as_posix()
        lang = SUPPORTED_EXTENSIONS.get(fpath.suffix.lower())

        parent_fs = repo_root
        parent_node = root_node
        for part in rel.parts[:-1]:
            parent_fs = parent_fs / part
            if parent_fs not in folder_nodes:
                node = TreeNode(name=part, type="folder",
                                path=_relposix(repo_root, parent_fs))
                folder_nodes[parent_fs] = node
                parent_node.children.append(node)
            parent_node = folder_nodes[parent_fs]

        file_node = TreeNode(name=rel.name, type="file", path=rel_posix, language=lang)
        parent_node.children.append(file_node)

        if lang:
            symbols, imports, source_text = parse_file_rich(fpath, lang, rel_posix)
            file_node.children.extend(symbols)
            file_node.dependencies = imports
            file_sources[rel_posix] = source_text
            all_file_info[rel_posix] = {
                "symbols": [s.name for s in symbols],
                "imports": imports,
            }
        else:
            try:
                file_sources[rel_posix] = fpath.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                file_sources[rel_posix] = ""

    # Populate usages
    all_nodes: List[TreeNode] = []
    def _collect(n):
        all_nodes.append(n)
        for c in n.children:
            _collect(c)
    _collect(root_node)

    symbol_nodes = [n for n in all_nodes if n.type in ("function", "class") and n.name]
    for sym in symbol_nodes:
        for rp, src in file_sources.items():
            if rp == sym.path:
                continue
            if sym.name in src:
                sym.usages.append(rp)

    return root_node, file_sources, all_file_info

# ---------------------------------------------------------------------------
# AI: Generate the full 6-level deep feature tree
# ---------------------------------------------------------------------------

def generate_deep_feature_tree(client: OpenAI, model: str,
                               repo_root: Path,
                               all_rel_files: List[str],
                               file_info: Dict[str, Dict]) -> Optional[dict]:
    readme = _read_first_file(repo_root,
                              ["README.md", "readme.md", "README.txt", "README.rst"],
                              max_chars=8000)
    package_json = _read_first_file(repo_root, ["package.json"], max_chars=5000)
    pyproject = _read_first_file(repo_root, ["pyproject.toml", "setup.py", "setup.cfg"],
                                 max_chars=4000)

    top_folders = sorted({p.split("/", 1)[0] for p in all_rel_files if "/" in p})[:80]
    root_files = sorted([p for p in all_rel_files if "/" not in p])[:60]

    compact_info: List[dict] = []
    for rp in all_rel_files[:500]:
        entry: dict = {"path": rp}
        info = file_info.get(rp)
        if info:
            if info.get("symbols"):
                entry["symbols"] = info["symbols"][:20]
            if info.get("imports"):
                entry["imports"] = [imp[:80] for imp in info["imports"][:10]]
        compact_info.append(entry)

    prompt = f"""You are generating a DEEP, multi-level, feature-first repository map for an interactive tree visualization.

The tree MUST go from high-level English business concepts all the way down to code-level detail.
Here is the exact level structure you MUST follow:

LEVEL 1 - Business Domains / Services (top level, pure English)
  Example: "Services", "Infrastructure", "Shared libraries"

LEVEL 2 - Service Types / Sub-domains (click to expand)
  Example: "Transfer Services", "VIP Car Rental", "Authentication"

LEVEL 3 - Service Components / Capabilities (click to expand)
  Example: "Arrival Services", "Departure Services", "Booking Flow"

LEVEL 4 - Features (click to expand)
  Example: "Meet & Assist", "Pricing Calculation", "Vehicle Assignment"

LEVEL 5 - Code Files (click to expand) — here you transition to actual code
  Show the actual file with its functions, dependencies, and API calls as children.
  Each file node should have type "file" and include the actual repo-relative path.

LEVEL 6 - Functions / Code Details
  Each function should have: name, purpose (English), line_start, line_end, logic_flow (array of English steps),
  api_calls (array of function/endpoint names called), dependencies (imports used).

CRITICAL RULES:
- Do NOT invent features that don't exist in the code. Base everything on the actual file paths, README, and symbol names below.
- Use real file paths from the list below. The "path" field for file nodes MUST match an actual repo-relative path.
- Every leaf must eventually reach real code (files/functions). The tree is useless without code mapping.
- Produce at LEAST 3 levels of English hierarchy before reaching code files.
- For function nodes, set type="function" and include line_start/line_end if you can infer them from symbol info.
- Keep node names short and readable (they need to fit in a tree node visually).

IMPORTANT: Return STRICT, VALID JSON ONLY. Escape all special characters in strings (double quotes as \\", backslashes as \\\\, newlines as \\n). No markdown fences, no comments, no trailing commas.

Return this exact shape:
{{
  "repo_description": string,
  "repo_details": string,
  "tree": [
    {{
      "name": string,
      "type": string,
      "description": string,
      "details": string,
      "path": string,
      "children": [ ... recursive same shape ... ],
      "purpose": string,
      "line_start": number or null,
      "line_end": number or null,
      "logic_flow": [string, ...] or [],
      "api_calls": [string, ...] or [],
      "dependencies": [string, ...] or []
    }}
  ]
}}

Types to use: "domain", "service", "component", "feature", "file", "function", "class", "api_call", "dependency_group"

=== REPO INFO ===
Repo name: {repo_root.name}
Top-level folders: {json.dumps(top_folders)}
Root files: {json.dumps(root_files)}

README (excerpt):
{readme}

package.json (excerpt):
{package_json}

pyproject.toml / setup.py (excerpt):
{pyproject}

Files with symbols and imports (sample):
{json.dumps(compact_info, ensure_ascii=False)}
""".strip()

    print(f"[info] Generating deep feature tree with {model}...")
    raw = _safe_openai_call(client, model, prompt, max_tokens=16000)
    data = _parse_llm_json(raw)
    if isinstance(data, dict) and isinstance(data.get("tree"), list):
        return data
    return None


def _spec_to_tree_node(spec: dict) -> TreeNode:
    """Recursively convert an AI-generated spec dict into a TreeNode tree."""
    name = (spec.get("name") or "").strip() or "(unnamed)"
    ntype = (spec.get("type") or "feature").strip()
    desc = (spec.get("description") or "").strip()
    details = (spec.get("details") or "").strip()
    path = (spec.get("path") or "").strip()
    purpose = (spec.get("purpose") or "").strip()
    line_start = spec.get("line_start")
    line_end = spec.get("line_end")
    logic_flow = spec.get("logic_flow") if isinstance(spec.get("logic_flow"), list) else []
    logic_flow = [str(x) for x in logic_flow if x]
    api_calls = spec.get("api_calls") if isinstance(spec.get("api_calls"), list) else []
    api_calls = [str(x) for x in api_calls if x]
    deps = spec.get("dependencies") if isinstance(spec.get("dependencies"), list) else []
    deps = [str(x) for x in deps if x]

    node = TreeNode(
        name=name, type=ntype, path=path, description=desc, details=details,
        purpose=purpose,
        line_start=int(line_start) if isinstance(line_start, (int, float)) else None,
        line_end=int(line_end) if isinstance(line_end, (int, float)) else None,
        logic_flow=logic_flow,
        api_calls=api_calls,
        dependencies=deps,
    )

    children_specs = spec.get("children") if isinstance(spec.get("children"), list) else []
    for ch in children_specs:
        if isinstance(ch, dict):
            node.children.append(_spec_to_tree_node(ch))

    return node

# ---------------------------------------------------------------------------
# AI: Enrich file-level nodes with detailed function analysis
# ---------------------------------------------------------------------------

def _build_enrich_prompt(file_data: list) -> str:
    return f"""Analyze these source files and return enriched metadata.

For EACH file, return:
- file_purpose: 2-3 sentences — what this file does, its role, key responsibilities.
- file_explanation: 3-5 sentences — HOW this file works, patterns used, data flow, how it connects to the rest of the system. Write like developer docs for a newcomer.
- For each function/class in the file:
  - purpose: 1-2 sentences — what it does, inputs/outputs.
  - explanation: 3-6 sentences — HOW it works internally: what it checks, how it transforms data, edge cases, return values in different scenarios. Write like short developer docs.
  - logic_flow: array of step-by-step descriptions of internal logic
  - api_calls: external function/endpoint names called
  - dependencies: key imports/libraries used

CRITICAL: Return STRICT VALID JSON only. Escape all special characters (double quotes as \\", backslashes as \\\\, newlines as \\n). No markdown, no comments, no trailing commas. Keep each string value under 300 characters.

Return exactly:
{{
  "files": [
    {{
      "path": string,
      "file_purpose": string,
      "file_explanation": string,
      "symbols": [
        {{
          "name": string,
          "purpose": string,
          "explanation": string,
          "logic_flow": [string],
          "api_calls": [string],
          "dependencies": [string]
        }}
      ]
    }}
  ]
}}

Files:
{json.dumps(file_data, ensure_ascii=False)}""".strip()


def _apply_enrichment(file_node: TreeNode, fdata: dict):
    """Apply AI-generated enrichment data onto a file TreeNode."""
    fp = (fdata.get("file_purpose") or "").strip()
    fe = (fdata.get("file_explanation") or "").strip()
    if fp:
        file_node.purpose = fp
        if not file_node.description:
            file_node.description = fp
    if fe:
        file_node.explanation = fe

    sym_map = {}
    for s in (fdata.get("symbols") or []):
        if isinstance(s, dict) and s.get("name"):
            sym_map[s["name"]] = s

    for child in file_node.children:
        if child.type not in ("function", "class"):
            continue
        sdata = sym_map.get(child.name)
        if not sdata:
            continue
        p = (sdata.get("purpose") or "").strip()
        if p:
            child.purpose = p
            if not child.description:
                child.description = p
        e = (sdata.get("explanation") or "").strip()
        if e:
            child.explanation = e
        child.logic_flow = [str(x) for x in (sdata.get("logic_flow") or []) if x]
        child.api_calls = [str(x) for x in (sdata.get("api_calls") or []) if x]
        child.dependencies = [str(x) for x in (sdata.get("dependencies") or []) if x]


def _prepare_file_data(fn: TreeNode, file_sources: Dict[str, str]) -> dict:
    src = file_sources.get(fn.path, "")
    if len(src) > 3000:
        src = src[:3000] + "\n// ... (truncated)"
    syms = [{"name": c.name, "type": c.type,
             "line_start": c.line_start, "line_end": c.line_end}
            for c in fn.children if c.type in ("function", "class")]
    return {"path": fn.path, "language": fn.language or "", "source": src, "symbols": syms}


def enrich_files_with_ai(client: OpenAI, model: str,
                         file_sources: Dict[str, str],
                         code_root: TreeNode,
                         max_files: int = 999) -> None:
    """Enrich ALL code files with AI-generated descriptions and explanations."""
    file_nodes: List[TreeNode] = []

    def _collect_files(n: TreeNode):
        if n.type == "file" and n.path and n.path in file_sources:
            file_nodes.append(n)
        for c in n.children:
            _collect_files(c)

    _collect_files(code_root)

    file_nodes.sort(key=lambda n: len(n.children), reverse=True)
    batch = file_nodes[:max_files]
    if not batch:
        return

    print(f"[info] Enriching {len(batch)} files with AI function analysis...")

    BATCH = 3
    failed_singles: List[TreeNode] = []

    for i in range(0, len(batch), BATCH):
        chunk = batch[i:i + BATCH]
        file_data = [_prepare_file_data(fn, file_sources) for fn in chunk]
        prompt = _build_enrich_prompt(file_data)

        try:
            raw = _safe_openai_call(client, model, prompt, max_tokens=6000)
            data = _parse_llm_json(raw)
            if not isinstance(data, dict) or "files" not in data:
                failed_singles.extend(chunk)
                continue

            by_path = {f["path"]: f for f in data["files"] if isinstance(f, dict) and "path" in f}
            for fn in chunk:
                fdata = by_path.get(fn.path)
                if fdata:
                    _apply_enrichment(fn, fdata)
                else:
                    failed_singles.append(fn)

        except Exception as e:
            print(f"[warn] Batch enrichment failed ({len(chunk)} files): {e!r}")
            failed_singles.extend(chunk)

    if failed_singles:
        print(f"[info] Retrying {len(failed_singles)} files individually...")
        for fn in failed_singles:
            file_data = [_prepare_file_data(fn, file_sources)]
            prompt = _build_enrich_prompt(file_data)
            try:
                raw = _safe_openai_call(client, model, prompt, max_tokens=3000)
                data = _parse_llm_json(raw)
                if isinstance(data, dict) and "files" in data:
                    for fdata in data["files"]:
                        if isinstance(fdata, dict):
                            _apply_enrichment(fn, fdata)
                            break
            except Exception as e:
                print(f"[warn] Single file enrichment failed for {fn.path}: {e!r}")

# ---------------------------------------------------------------------------
# Merge AI feature tree with real code nodes
# ---------------------------------------------------------------------------

def _clone_subtree(node: TreeNode) -> TreeNode:
    c = TreeNode(
        name=node.name, type=node.type, path=node.path,
        description=node.description, details=node.details,
        language=node.language, usages=list(node.usages or []),
        line_start=node.line_start, line_end=node.line_end,
        purpose=node.purpose, explanation=node.explanation,
        logic_flow=list(node.logic_flow or []),
        dependencies=list(node.dependencies or []),
        api_calls=list(node.api_calls or []),
        code_sample=node.code_sample,
    )
    c.children = [_clone_subtree(ch) for ch in (node.children or [])]
    return c


def _index_file_nodes(root: TreeNode) -> Dict[str, TreeNode]:
    out: Dict[str, TreeNode] = {}
    def dfs(n):
        if n.type == "file" and n.path:
            out[n.path] = n
        for c in n.children:
            dfs(c)
    dfs(root)
    return out


def _graft_real_code(ai_node: TreeNode, file_lookup: Dict[str, TreeNode]):
    """Where the AI tree references a real file path, replace with the real parsed node."""
    if ai_node.type == "file" and ai_node.path and ai_node.path in file_lookup:
        real = file_lookup[ai_node.path]
        cloned = _clone_subtree(real)
        # Preserve AI descriptions if the real node doesn't have them
        if ai_node.description and not cloned.description:
            cloned.description = ai_node.description
        if ai_node.details and not cloned.details:
            cloned.details = ai_node.details
        if ai_node.purpose and not cloned.purpose:
            cloned.purpose = ai_node.purpose
        ai_node.children = cloned.children
        ai_node.language = cloned.language or ai_node.language
        ai_node.dependencies = cloned.dependencies or ai_node.dependencies
        ai_node.line_start = cloned.line_start or ai_node.line_start
        ai_node.line_end = cloned.line_end or ai_node.line_end
        return

    for child in ai_node.children:
        _graft_real_code(child, file_lookup)


def build_full_tree(client: Optional[OpenAI], model: str,
                    repo_root: Path,
                    code_root: TreeNode,
                    file_sources: Dict[str, str],
                    file_info: Dict[str, Dict]) -> TreeNode:
    file_lookup = _index_file_nodes(code_root)
    all_rel_files = sorted(file_lookup.keys())

    features_root = TreeNode(
        name="Features & Architecture",
        type="features",
        path="",
        description="High-level view: business domains, services, components, then code.",
        details="Navigate from business concepts down to individual functions and lines of code.",
    )

    ai_data = None
    if client:
        try:
            ai_data = generate_deep_feature_tree(client, model, repo_root,
                                                  all_rel_files, file_info)
        except Exception as e:
            print(f"[warn] Deep feature tree generation failed: {e!r}")

    if ai_data and isinstance(ai_data.get("tree"), list) and ai_data["tree"]:
        for spec in ai_data["tree"]:
            if isinstance(spec, dict):
                node = _spec_to_tree_node(spec)
                _graft_real_code(node, file_lookup)
                features_root.children.append(node)

        repo_desc = (ai_data.get("repo_description") or "").strip()
        repo_details = (ai_data.get("repo_details") or "").strip()
    else:
        # Fallback: group by top-level folder
        groups: Dict[str, List[str]] = {}
        for p in all_rel_files:
            seg = p.split("/", 1)[0] if "/" in p else "(root files)"
            groups.setdefault(seg, []).append(p)
        for seg in sorted(groups.keys(), key=lambda s: (s == "(root files)", s.lower())):
            node = TreeNode(name=seg, type="component", path="",
                            description=f"Code area: {seg}")
            for fp in sorted(groups[seg])[:60]:
                src = file_lookup.get(fp)
                node.children.append(
                    _clone_subtree(src) if src else TreeNode(name=Path(fp).name, type="file", path=fp))
            features_root.children.append(node)
        repo_desc = "Feature-first repository map with code drill-down."
        repo_details = "Start from Features for high-level understanding, then drill into Code for implementation."

    code_root_clone = _clone_subtree(code_root)
    code_root_clone.name = "Code (all files)"
    code_root_clone.type = "code"
    code_root_clone.description = "Full file-tree view: folders, files, functions, classes."

    root = TreeNode(
        name=repo_root.name,
        type="repo",
        path=".",
        description=repo_desc,
        details=repo_details,
        children=[features_root, code_root_clone],
    )
    return root

# ---------------------------------------------------------------------------
# Fallback descriptions
# ---------------------------------------------------------------------------

def ensure_fallback_descriptions(root: TreeNode):
    """Ensure every node has description, purpose, explanation, and details filled in."""
    stack = [root]
    while stack:
        n = stack.pop()
        _ensure_node_content(n)
        stack.extend(n.children or [])


def _ensure_node_content(n: TreeNode):
    base = n.name or "(unnamed)"
    t = n.type
    child_names = [c.name for c in (n.children or []) if c.name]

    if not (n.description or "").strip():
        n.description = _gen_description(n, base, t, child_names)
    if not (n.purpose or "").strip():
        n.purpose = n.description
    if not (n.explanation or "").strip():
        n.explanation = _gen_explanation(n, base, t, child_names)
    if not (n.details or "").strip():
        n.details = n.description


def _gen_description(n: TreeNode, base: str, t: str, child_names: List[str]) -> str:
    if t == "repo":
        return f"Repository: {base}. Contains {len(n.children or [])} top-level sections."
    if t in ("features", "feature", "domain", "service", "component", "capability",
             "architecture", "layer", "flow"):
        if child_names:
            return f"{base} — includes {', '.join(child_names[:5])}{'...' if len(child_names) > 5 else ''}."
        return base
    if t == "folder":
        file_count = sum(1 for c in (n.children or []) if c.type == "file")
        dir_count = sum(1 for c in (n.children or []) if c.type == "folder")
        parts = []
        if file_count:
            parts.append(f"{file_count} file{'s' if file_count != 1 else ''}")
        if dir_count:
            parts.append(f"{dir_count} subfolder{'s' if dir_count != 1 else ''}")
        contents = f" containing {' and '.join(parts)}" if parts else ""
        return f"Directory '{base}'{contents}."
    if t == "code":
        return "Complete file tree with all source code, folders, and parsed symbols."
    if t == "file":
        lang = (n.language or "source").capitalize()
        funcs = [c.name for c in (n.children or []) if c.type == "function"]
        classes = [c.name for c in (n.children or []) if c.type == "class"]
        parts = []
        if classes:
            parts.append(f"classes: {', '.join(classes[:4])}")
        if funcs:
            parts.append(f"functions: {', '.join(funcs[:6])}")
        detail = f" Defines {'; '.join(parts)}." if parts else ""
        deps = n.dependencies[:4] if n.dependencies else []
        dep_str = f" Imports: {', '.join(deps)}." if deps else ""
        return f"{lang} file '{base}'.{detail}{dep_str}"
    if t == "function":
        loc = f" at lines {n.line_start}-{n.line_end}" if n.line_start and n.line_end else ""
        parent_hint = f" in {n.path}" if n.path else ""
        return f"Function '{base}'{loc}{parent_hint}."
    if t == "class":
        methods = [c.name for c in (n.children or []) if c.type == "function"]
        method_str = f" Methods: {', '.join(methods[:6])}." if methods else ""
        return f"Class '{base}'.{method_str}"
    return base


def _gen_explanation(n: TreeNode, base: str, t: str, child_names: List[str]) -> str:
    if t == "repo":
        return f"This repository contains the full source for '{base}'. Browse Features & Architecture for a high-level overview, or Code for the raw file tree."
    if t in ("features", "feature", "domain", "service", "component", "capability",
             "architecture", "layer", "flow"):
        if child_names:
            return f"This section groups related functionality under '{base}'. It contains: {', '.join(child_names[:8])}. Expand each to drill down into implementation details."
        return f"This section represents the '{base}' area of the codebase."
    if t == "folder":
        if child_names:
            return f"The '{base}' directory organizes code into: {', '.join(child_names[:8])}. Each entry represents a file or subfolder with its own responsibilities."
        return f"Directory '{base}' in the project structure."
    if t == "code":
        return "This is the raw file-system view of the repository. Every folder, file, function, and class is listed here with parsed source details."
    if t == "file":
        lang = (n.language or "source").capitalize()
        funcs = [c for c in (n.children or []) if c.type == "function"]
        classes = [c for c in (n.children or []) if c.type == "class"]
        parts = []
        if n.path:
            parts.append(f"Located at '{n.path}'.")
        if classes:
            parts.append(f"Defines {len(classes)} class(es): {', '.join(c.name for c in classes[:4])}.")
        if funcs:
            parts.append(f"Contains {len(funcs)} function(s): {', '.join(f.name for f in funcs[:6])}.")
        if n.dependencies:
            parts.append(f"Key imports: {', '.join(n.dependencies[:5])}.")
        return f"{lang} source file. " + " ".join(parts) if parts else f"{lang} source file '{base}'."
    if t == "function":
        loc = f" (lines {n.line_start}-{n.line_end})" if n.line_start and n.line_end else ""
        deps = f" Uses: {', '.join(n.dependencies[:4])}." if n.dependencies else ""
        apis = f" Calls: {', '.join(n.api_calls[:4])}." if n.api_calls else ""
        return f"Function '{base}' defined{loc} in '{n.path or 'unknown'}'.{deps}{apis}"
    if t == "class":
        methods = [c.name for c in (n.children or []) if c.type == "function"]
        if methods:
            return f"Class '{base}' with methods: {', '.join(methods[:8])}. Expand to see each method's implementation details."
        return f"Class '{base}' defined in '{n.path or 'unknown'}'."
    return n.description or base

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv: List[str]) -> int:
    if len(argv) != 2:
        print("Usage: python treemain.py [github repo url]", file=sys.stderr)
        return 1

    repo_url = argv[1]
    if "github.com" not in repo_url:
        print("Error: only GitHub URLs are supported for now.", file=sys.stderr)
        return 1

    base_dir = Path(__file__).resolve().parent
    output_json = base_dir / "tree.json"
    clone_root = base_dir / ".repos"

    try:
        repo_path = clone_repo(repo_url, clone_root)
    except Exception as e:
        print(f"[fatal] Failed to clone repository: {e}", file=sys.stderr)
        return 1

    try:
        files = iter_source_files(repo_path)
        if not files:
            print("[info] No supported source files found; creating minimal tree.")

        print(f"[info] Parsing {len(files)} source files...")
        code_root, file_sources, file_info = build_code_tree(repo_path, files)

        api_key = os.getenv("OPENAI_API_KEY")
        client = OpenAI(api_key=api_key) if api_key else None
        model = os.getenv("OPENAI_MODEL") or OPENAI_MODEL

        if client:
            enrich_files_with_ai(client, model, file_sources, code_root,
                                 max_files=int(os.getenv("ENRICH_MAX_FILES", "999")))

        root = build_full_tree(client, model, repo_path, code_root, file_sources, file_info)
        ensure_fallback_descriptions(root)

        with output_json.open("w", encoding="utf-8") as f:
            json.dump(root.to_dict(), f, indent=2)
        print(f"[ok] Wrote repository tree to {output_json}")
        return 0
    finally:
        pass


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
