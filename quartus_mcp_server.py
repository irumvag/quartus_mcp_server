#!/usr/bin/env python3
"""
Quartus II 13.1 MCP Server — v2
Exposes Quartus II 13.1 (64-bit) to Claude Code via the Model Context Protocol.

Design:
- FastMCP API (mcp >= 1.0)
- Stateless: every call opens -> acts -> closes (avoids .qpf.lck conflicts)
- Read operations parse QSF/RPT files directly in Python (no Tcl needed)
- Tcl / quartus executables used only where genuinely required
- ALL logging goes to stderr; stdout is reserved for the MCP JSON-RPC wire
"""

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Logging — stderr ONLY
# ---------------------------------------------------------------------------
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [quartus-mcp] %(levelname)s %(message)s",
)
log = logging.getLogger("quartus-mcp")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
QUARTUS_ROOTDIR = os.environ.get("QUARTUS_ROOTDIR", r"C:\altera\13.1\quartus")
QUARTUS_BIN = os.environ.get("QUARTUS_BIN", str(Path(QUARTUS_ROOTDIR) / "bin64"))
MODELSIM_BIN = os.environ.get("MODELSIM_BIN", r"C:\altera\13.1\modelsim_ase\win32aloem")
QUARTUS_SH  = str(Path(QUARTUS_BIN) / "quartus_sh.exe")
QUARTUS_CPF = str(Path(QUARTUS_BIN) / "quartus_cpf.exe")
QUARTUS_EDA = str(Path(QUARTUS_BIN) / "quartus_eda.exe")
QUARTUS_MAP = str(Path(QUARTUS_BIN) / "quartus_map.exe")
QUARTUS_FIT = str(Path(QUARTUS_BIN) / "quartus_fit.exe")
QUARTUS_ASM = str(Path(QUARTUS_BIN) / "quartus_asm.exe")
QUARTUS_STA = str(Path(QUARTUS_BIN) / "quartus_sta.exe")
QUARTUS_PGM = str(Path(QUARTUS_BIN) / "quartus_pgm.exe")
QUARTUS_POW = str(Path(QUARTUS_BIN) / "quartus_pow.exe")
QUARTUS_DRC = str(Path(QUARTUS_BIN) / "quartus_drc.exe")

DEFAULT_PROJECT_DIR = os.environ.get(
    "QUARTUS_PROJECT_DIR", r"C:\Users\Chairman\Documents\1CST_UR Room\zero\Quartus2"
)

QUARTUS_ENV: dict = {
    **os.environ,
    "QUARTUS_ROOTDIR": QUARTUS_ROOTDIR,
    "QUARTUS_ROOTDIR_OVERRIDE": os.environ.get("QUARTUS_ROOTDIR_OVERRIDE", QUARTUS_ROOTDIR),
}

# ---------------------------------------------------------------------------
# MCP server instance
# ---------------------------------------------------------------------------
mcp = FastMCP("Quartus II 13.1")

# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def run_quartus(cmd: list, cwd: Optional[str] = None, timeout: int = 300) -> dict:
    """Run a Quartus II executable and return {success, stdout, stderr, returncode}."""
    log.info("run_quartus: %s (cwd=%s, timeout=%ds)", Path(cmd[0]).name, cwd, timeout)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
            env=QUARTUS_ENV,
        )
        log.info("returncode=%d", result.returncode)
        return {
            "success": result.returncode == 0,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "returncode": result.returncode,
        }
    except subprocess.TimeoutExpired:
        log.warning("Timed out after %ds: %s", timeout, cmd[0])
        return {"success": False, "stdout": "",
                "stderr": f"Timed out after {timeout}s", "returncode": -1}
    except FileNotFoundError as e:
        log.error("Executable not found: %s", e)
        return {"success": False, "stdout": "",
                "stderr": f"Executable not found: {e}", "returncode": -1}
    except Exception as e:
        log.error("run_quartus error: %s", e)
        return {"success": False, "stdout": "", "stderr": str(e), "returncode": -1}


def run_tcl(tcl_code: str, cwd: Optional[str] = None, timeout: int = 300) -> dict:
    """Write tcl_code to a temp file and run it through quartus_sh -t."""
    work_dir = cwd or DEFAULT_PROJECT_DIR
    os.makedirs(work_dir, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".tcl", delete=False, dir=work_dir
    ) as tf:
        tf.write(tcl_code)
        tcl_path = tf.name
    log.info("run_tcl: temp=%s", tcl_path)
    try:
        return run_quartus([QUARTUS_SH, "-t", tcl_path], cwd=work_dir, timeout=timeout)
    finally:
        try:
            os.unlink(tcl_path)
        except OSError:
            pass


def run_sta_tcl(tcl_code: str, cwd: str, timeout: int = 300) -> dict:
    """Run Tcl through quartus_sta -t (the ::quartus::sta package only exists there)."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".tcl", delete=False, dir=cwd) as tf:
        tf.write(tcl_code)
        tcl_path = tf.name
    try:
        return run_quartus([QUARTUS_STA, "-t", tcl_path], cwd=cwd, timeout=timeout)
    finally:
        try:
            os.unlink(tcl_path)
        except OSError:
            pass


def resolve_project(project_path: str) -> tuple:
    """Return (qpf_path, project_dir, revision) from a .qpf path or directory."""
    p = Path(project_path)
    if p.suffix.lower() == ".qpf":
        if not p.exists():
            raise ValueError(f".qpf file not found: {p}")
        qpf = p
    elif p.is_dir():
        qpf_files = list(p.glob("*.qpf"))
        if not qpf_files:
            raise ValueError(f"No .qpf file found in directory: {p}")
        qpf = sorted(qpf_files)[0]
    else:
        raise ValueError(f"project_path must be a .qpf file or directory: {project_path}")
    revision = _read_revision(str(qpf))
    return str(qpf), str(qpf.parent), revision


def _read_revision(qpf_path: str) -> str:
    """Extract the revision name from a .qpf file."""
    text = Path(qpf_path).read_text(errors="replace")
    m = re.search(r'^PROJECT_REVISION\s*=\s*"?(\S+?)"?\s*$', text, re.MULTILINE)
    return m.group(1).rstrip('"') if m else Path(qpf_path).stem


def find_qsf(proj_dir: str, revision: str) -> Optional[str]:
    """Return path to the project's .qsf file, or None if not found."""
    qsf = Path(proj_dir) / f"{revision}.qsf"
    if qsf.exists():
        return str(qsf)
    qsfs = sorted(Path(proj_dir).glob("*.qsf"))
    return str(qsfs[0]) if qsfs else None


def parse_qsf(qsf_path: str) -> list:
    """
    Parse a QSF file and return a list of dicts: {name, value}.
    Handles both quoted and unquoted values.
    """
    assignments = []
    try:
        for line in Path(qsf_path).read_text(errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r'set_global_assignment\s+-name\s+(\S+)\s+(.*)', line)
            if m:
                name = m.group(1)
                val  = m.group(2).strip().strip('"')
                assignments.append({"name": name, "value": val})
    except OSError:
        pass
    return assignments


def parse_qsf_pins(qsf_path: str) -> list:
    """Extract set_location_assignment lines from a QSF file."""
    pins = []
    try:
        for line in Path(qsf_path).read_text(errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r'set_location_assignment\s+(PIN_\S+)\s+-to\s+(\S+)', line)
            if m:
                pins.append({"location": m.group(1), "signal": m.group(2)})
    except OSError:
        pass
    return pins


def _unquote(token: str) -> str:
    """Strip Tcl quoting ("x" or {x}) from a QSF token."""
    token = token.strip()
    if len(token) >= 2 and ((token[0] == '"' and token[-1] == '"') or
                            (token[0] == "{" and token[-1] == "}")):
        return token[1:-1]
    return token


_TOKEN = r'(?:"[^"]*"|\{[^}]*\}|\S+)'


def parse_qsf_instances(qsf_path: str) -> list:
    """Extract set_instance_assignment lines: {name, value, to, from, section_id}."""
    out = []
    try:
        for line in Path(qsf_path).read_text(errors="replace").splitlines():
            line = line.strip()
            if not line.startswith("set_instance_assignment"):
                continue
            name = re.search(rf'-name\s+({_TOKEN})', line)
            to = re.search(rf'-to\s+({_TOKEN})', line)
            frm = re.search(rf'-from\s+({_TOKEN})', line)
            sec = re.search(rf'-section_id\s+({_TOKEN})', line)
            # value = the token right after the -name NAME pair
            val = re.search(rf'-name\s+{_TOKEN}\s+({_TOKEN})', line)
            if not name:
                continue
            out.append({
                "name": _unquote(name.group(1)),
                "value": _unquote(val.group(1)) if val and not val.group(1).startswith("-") else "",
                "to": _unquote(to.group(1)) if to else "",
                "from": _unquote(frm.group(1)) if frm else "",
                "section_id": _unquote(sec.group(1)) if sec else "",
            })
    except OSError:
        pass
    return out


def tcl_brace(s: str) -> str:
    """Brace-quote a value for Tcl (rejects unbalanced braces)."""
    if s.count("{") != s.count("}"):
        raise ValueError(f"Unbalanced braces in value: {s!r}")
    return "{" + s + "}"


def latest(proj_dir: str, pattern: str) -> Optional[Path]:
    files = sorted(Path(proj_dir).glob(pattern), key=lambda f: f.stat().st_mtime, reverse=True)
    return files[0] if files else None


def parse_rpt_tables(text: str, title: str) -> list:
    """Parse every ';'-delimited Quartus report table whose title line contains `title`.
    Returns [{"title": str, "rows": [dict keyed by column header]}]."""
    lines = text.splitlines()
    tables = []
    for i, line in enumerate(lines):
        s = line.strip()
        # Title rows look like "; Slow Model Fmax Summary ;" (single cell)
        if title not in s or not s.startswith(";") or s.strip(";").count(";") != 0:
            continue
        k = i + 1
        while k < len(lines) and not lines[k].strip().startswith(";"):
            k += 1
        if k >= len(lines):
            continue
        headers = [h.strip() for h in lines[k].strip().strip(";").split(";")]
        rows = []
        for row in lines[k + 1:]:
            r = row.strip()
            if r.startswith("+"):
                continue
            if not r.startswith(";"):
                break
            cells = [c.strip() for c in r.strip(";").split(";")]
            rows.append(dict(zip(headers, cells)))
        tables.append({"title": s.strip(";").strip(), "rows": rows})
    return tables


def j(data: Any) -> str:
    """JSON-encode data to a string."""
    return json.dumps(data, indent=2)


def truncate(text: str, limit: int = 4000) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + f"\n... [{len(text) - limit} chars omitted] ...\n" + text[-half:]


# ---------------------------------------------------------------------------
# 1. Project Management
# ---------------------------------------------------------------------------

@mcp.tool()
def create_project(name: str, directory: str, family: str, device: str) -> str:
    """Create a new Quartus II project with the given device family and part number.

    Args:
        name: Project name (also used as top-level entity name)
        directory: Directory where the project will be created
        family: Device family e.g. 'Cyclone IV E'
        device: Device part number e.g. 'EP4CE115F29C7'
    """
    os.makedirs(directory, exist_ok=True)
    tcl = textwrap.dedent(f"""\
        package require ::quartus::project
        cd {{{directory}}}
        if {{[project_exists {{{name}}}]}} {{
            project_open -revision {{{name}}} {{{name}}}
        }} else {{
            project_new -revision {{{name}}} {{{name}}}
        }}
        set_global_assignment -name FAMILY {{{family}}}
        set_global_assignment -name DEVICE {{{device}}}
        set_global_assignment -name TOP_LEVEL_ENTITY {{{name}}}
        export_assignments
        project_close
        puts "PROJECT_CREATED:{name}"
    """)
    r = run_tcl(tcl, cwd=directory)
    if "PROJECT_CREATED" in r["stdout"]:
        return j({"created": True, "project": name, "directory": directory,
                  "family": family, "device": device})
    return j({"error": r["stderr"][-800:] or r["stdout"][-400:] or "Unknown error"})


@mcp.tool()
def get_project_info(project_path: str) -> str:
    """Get metadata about a Quartus II project: family, device, top-level entity, file count.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    info: dict = {"revision": revision, "qpf": qpf, "directory": proj_dir}
    qsf_path = find_qsf(proj_dir, revision)
    if qsf_path:
        info["qsf"] = qsf_path
        assignments = parse_qsf(qsf_path)
        for a in assignments:
            if a["name"] in ("FAMILY", "DEVICE", "TOP_LEVEL_ENTITY"):
                info[a["name"].lower()] = a["value"]
        info["source_file_count"] = sum(1 for a in assignments if a["name"].endswith("_FILE"))
    return j(info)


@mcp.tool()
def list_projects(directory: str) -> str:
    """List all Quartus II projects (.qpf files) recursively in a directory.

    Args:
        directory: Root directory to search
    """
    p = Path(directory)
    if not p.is_dir():
        return j({"error": f"Directory not found: {directory}"})
    projects = [
        {"name": qpf.stem, "qpf": str(qpf), "directory": str(qpf.parent)}
        for qpf in sorted(p.rglob("*.qpf"))
    ]
    return j({"directory": directory, "projects": projects, "count": len(projects)})


@mcp.tool()
def close_project() -> str:
    """Close the current project. (Informational — server is stateless; each tool call manages its own session.)"""
    return j({"note": "Server is stateless. Each tool call opens and closes its own project session."})


@mcp.tool()
def archive_project(project_path: str, output_path: str) -> str:
    """Archive a Quartus II project to a .qar file.

    Args:
        project_path: Path to .qpf file or project directory
        output_path: Destination .qar archive file path
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    tcl = textwrap.dedent(f"""\
        package require ::quartus::project
        package require ::quartus::flow
        project_open -revision {{{revision}}} {{{qpf}}}
        execute_flow -archive -archive_file {{{output_path}}}
        project_close
        puts "ARCHIVED"
    """)
    r = run_tcl(tcl, cwd=proj_dir, timeout=180)
    return j({"archived": "ARCHIVED" in r["stdout"], "output_path": output_path,
              "stdout": r["stdout"][-1000:]})


# ---------------------------------------------------------------------------
# 2. Compilation & Synthesis
# ---------------------------------------------------------------------------

@mcp.tool()
def compile_project(project_path: str, flow: str = "full") -> str:
    """Compile a Quartus II project. Runs the specified flow stage.

    Args:
        project_path: Path to .qpf file or project directory
        flow: Stage to run — 'full' (all stages), 'map' (analysis+synthesis),
              'fit' (place and route), 'asm' (assembler / generate .sof),
              'sta' (static timing analysis)
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})

    flow = flow.lower().strip()
    if flow == "full":
        cmd = [QUARTUS_SH, "--flow", "compile", revision]
        timeout = 900
    elif flow == "map":
        cmd = [QUARTUS_MAP, revision, "--read_settings_files=on", "--write_settings_files=off"]
        timeout = 300
    elif flow == "fit":
        cmd = [QUARTUS_FIT, revision, "--read_settings_files=on", "--write_settings_files=off"]
        timeout = 300
    elif flow == "asm":
        cmd = [QUARTUS_ASM, revision, "--read_settings_files=on", "--write_settings_files=off"]
        timeout = 180
    elif flow == "sta":
        cmd = [QUARTUS_STA, revision, "--do_report_timing"]
        timeout = 180
    else:
        return j({"error": f"Unknown flow '{flow}'. Valid: full, map, fit, asm, sta"})

    r = run_quartus(cmd, cwd=proj_dir, timeout=timeout)
    return j({
        "flow": flow, "success": r["success"], "returncode": r["returncode"],
        "stdout": truncate(r["stdout"], 5000),
        "stderr": truncate(r["stderr"], 2000),
    })


@mcp.tool()
def run_analysis_synthesis(project_path: str) -> str:
    """Run Analysis and Synthesis only (quartus_map) on a project.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    r = run_quartus(
        [QUARTUS_MAP, revision, "--read_settings_files=on", "--write_settings_files=off"],
        cwd=proj_dir, timeout=300,
    )
    return j({"success": r["success"], "stdout": truncate(r["stdout"], 4000),
              "stderr": r["stderr"][-1000:]})


@mcp.tool()
def run_fitter(project_path: str) -> str:
    """Run the Fitter / Place & Route (quartus_fit) on a project.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    r = run_quartus(
        [QUARTUS_FIT, revision, "--read_settings_files=on", "--write_settings_files=off"],
        cwd=proj_dir, timeout=300,
    )
    return j({"success": r["success"], "stdout": truncate(r["stdout"], 4000),
              "stderr": r["stderr"][-1000:]})


@mcp.tool()
def run_assembler(project_path: str) -> str:
    """Run the Assembler (quartus_asm) to generate .sof and .pof programming files.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    r = run_quartus(
        [QUARTUS_ASM, revision, "--read_settings_files=on", "--write_settings_files=off"],
        cwd=proj_dir, timeout=180,
    )
    sof_files = [str(f) for f in Path(proj_dir).glob("**/*.sof")]
    pof_files = [str(f) for f in Path(proj_dir).glob("**/*.pof")]
    return j({"success": r["success"], "sof_files": sof_files, "pof_files": pof_files,
              "stdout": r["stdout"][-2000:]})


@mcp.tool()
def get_compilation_status(project_path: str) -> str:
    """Check the last compilation status and list generated artifact files.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        _, proj_dir, _ = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    p = Path(proj_dir)
    status: dict = {"directory": proj_dir, "artifacts": {}}
    for pattern, key in [
        ("*.flow.rpt", "flow_report"), ("*.sta.summary", "sta_summary"),
        ("*.map.rpt",  "map_report"),  ("*.fit.rpt",    "fit_report"),
        ("*.asm.rpt",  "asm_report"),  ("*.sof",        "sof"),
        ("*.pof",      "pof"),
    ]:
        files = sorted(p.glob(pattern), key=lambda f: f.stat().st_mtime, reverse=True)
        if files:
            status["artifacts"][key] = str(files[0])

    flow_rpt = status["artifacts"].get("flow_report")
    if flow_rpt:
        text = Path(flow_rpt).read_text(errors="replace")
        status["flow_passed"] = "Full Compilation was successful" in text
        keywords = ("Flow Status", "Quartus II Version", "Revision Name", "Top-level Entity",
                    "Family", "Device", "Total logic", "Total registers",
                    "Total pins", "Total memory", "Logic utilization")
        status["summary_lines"] = [
            line.strip() for line in text.splitlines()
            if any(kw in line for kw in keywords)
        ][:25]
    return j(status)


@mcp.tool()
def get_compilation_messages(project_path: str) -> str:
    """Extract errors, warnings, and critical warnings from all compilation report files.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        _, proj_dir, _ = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    messages: dict = {"errors": [], "warnings": [], "criticals": []}
    for rpt_file in sorted(Path(proj_dir).glob("*.rpt")):
        try:
            for line in rpt_file.read_text(errors="replace").splitlines():
                ls = line.strip()
                if re.match(r'Error\s*[\(:]', ls):
                    messages["errors"].append(ls)
                elif re.match(r'Critical Warning', ls):
                    messages["criticals"].append(ls)
                elif re.match(r'Warning\s*[\(:]', ls):
                    messages["warnings"].append(ls)
        except OSError:
            pass
    for key in messages:
        messages[key] = list(dict.fromkeys(messages[key]))[:100]
    return j({**messages,
              "error_count": len(messages["errors"]),
              "warning_count": len(messages["warnings"]),
              "critical_count": len(messages["criticals"])})


# ---------------------------------------------------------------------------
# 3. Timing Analysis
# ---------------------------------------------------------------------------

@mcp.tool()
def run_timing_analysis(project_path: str) -> str:
    """Run Static Timing Analysis (quartus_sta) on a compiled project.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    r = run_quartus([QUARTUS_STA, revision, "--do_report_timing"],
                    cwd=proj_dir, timeout=180)
    return j({"success": r["success"],
              "stdout": truncate(r["stdout"], 4000),
              "stderr": r["stderr"][-1000:]})


@mcp.tool()
def get_timing_summary(project_path: str) -> str:
    """Read and return the timing analysis summary (.sta.summary file).

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        _, proj_dir, _ = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    summaries = sorted(Path(proj_dir).glob("*.sta.summary"),
                       key=lambda f: f.stat().st_mtime, reverse=True)
    if not summaries:
        return j({"error": "No .sta.summary found. Run run_timing_analysis first."})
    text = summaries[0].read_text(errors="replace")
    return j({"file": str(summaries[0]), "content": text[:8000]})


@mcp.tool()
def get_clock_summary(project_path: str) -> str:
    """Get clock definitions and their frequency/period from the timing analysis summary.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        _, proj_dir, _ = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    summaries = sorted(Path(proj_dir).glob("*.sta.summary"),
                       key=lambda f: f.stat().st_mtime, reverse=True)
    clocks = []
    if summaries:
        text = summaries[0].read_text(errors="replace")
        # Match lines like: ; clk_name ; 1 ; 50.0 MHz ; 20.0 ns ;
        for line in text.splitlines():
            m = re.search(
                r';\s*(\S+)\s*;\s*\d+\s*;\s*([\d.]+)\s*MHz\s*;\s*([\d.]+)\s*ns', line
            )
            if m:
                clocks.append({"clock": m.group(1),
                                "frequency_mhz": m.group(2),
                                "period_ns": m.group(3)})
    return j({"clocks": clocks,
              "sta_summary_file": str(summaries[0]) if summaries else None})


@mcp.tool()
def get_timing_paths(project_path: str, from_node: str, to_node: str) -> str:
    """Get timing path information between two nodes via quartus_sta Tcl API.

    Args:
        project_path: Path to .qpf file or project directory
        from_node: Source node name (wildcards * supported)
        to_node: Destination node name (wildcards * supported)
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    tcl = textwrap.dedent(f"""\
        project_open -revision {{{revision}}} {{{qpf}}}
        create_timing_netlist
        read_sdc
        update_timing_netlist
        set paths [get_timing_paths -from {{{from_node}}} -to {{{to_node}}} -npaths 5]
        foreach_in_collection path $paths {{
            set delay [get_path_info $path -data_delay]
            set slack [get_path_info $path -slack]
            puts "PATH:$delay:$slack"
        }}
        delete_timing_netlist
        project_close
    """)
    r = run_sta_tcl(tcl, cwd=proj_dir, timeout=180)
    paths = []
    for line in r["stdout"].splitlines():
        if line.startswith("PATH:"):
            parts = line.split(":", 2)
            if len(parts) == 3:
                paths.append({"data_path_delay_ns": parts[1], "slack_ns": parts[2]})
    return j({"from": from_node, "to": to_node, "paths": paths,
              "raw_output": r["stdout"][:2000]})


# ---------------------------------------------------------------------------
# 4. Pin Assignment & Device
# ---------------------------------------------------------------------------

@mcp.tool()
def get_device_families() -> str:
    """List all FPGA/CPLD device families supported by this Quartus II installation."""
    tcl = textwrap.dedent("""\
        package require ::quartus::device
        foreach f [get_family_list] {
            puts "FAMILY:$f"
        }
    """)
    r = run_tcl(tcl, cwd=DEFAULT_PROJECT_DIR)
    families = [line.split(":", 1)[1] for line in r["stdout"].splitlines()
                if line.startswith("FAMILY:")]
    if not families:
        return j({"error": "Could not retrieve families", "stderr": r["stderr"][-500:]})
    return j({"families": families, "count": len(families)})


@mcp.tool()
def get_devices(family: str) -> str:
    """List all device part numbers for a given device family.

    Args:
        family: Device family name e.g. 'Cyclone IV E'
    """
    tcl = textwrap.dedent(f"""\
        package require ::quartus::device
        foreach p [get_part_list -family {{{family}}}] {{
            puts "DEVICE:$p"
        }}
    """)
    r = run_tcl(tcl, cwd=DEFAULT_PROJECT_DIR)
    devices = [line.split(":", 1)[1] for line in r["stdout"].splitlines()
               if line.startswith("DEVICE:")]
    return j({"family": family, "devices": devices, "count": len(devices)})


@mcp.tool()
def get_pin_assignments(project_path: str) -> str:
    """Get all pin location assignments for a project, parsed from the .qsf file.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    qsf_path = find_qsf(proj_dir, revision)
    if not qsf_path:
        return j({"error": f"No .qsf file found in {proj_dir}"})
    pins = parse_qsf_pins(qsf_path)
    return j({"pins": pins, "count": len(pins), "qsf": qsf_path})


@mcp.tool()
def set_pin_assignment(project_path: str, pin_name: str,
                       pin_location: str, io_standard: str = "") -> str:
    """Set a pin location assignment for a signal in the project.

    Args:
        project_path: Path to .qpf file or project directory
        pin_name: Signal/port name to assign
        pin_location: Pin location e.g. PIN_A1
        io_standard: I/O standard e.g. '3.3-V LVTTL' (optional)
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    io_line = (
        f'set_instance_assignment -name IO_STANDARD "{io_standard}" -to {{{pin_name}}}'
        if io_standard else ""
    )
    tcl = textwrap.dedent(f"""\
        package require ::quartus::project
        project_open -revision {{{revision}}} {{{qpf}}}
        set_location_assignment {pin_location} -to {{{pin_name}}}
        {io_line}
        export_assignments
        project_close
        puts "PIN_SET"
    """)
    r = run_tcl(tcl, cwd=proj_dir)
    return j({"set": "PIN_SET" in r["stdout"], "pin": pin_name,
              "location": pin_location, "io_standard": io_standard,
              "stdout": r["stdout"][-300:]})


@mcp.tool()
def remove_pin_assignment(project_path: str, pin_name: str) -> str:
    """Remove pin location and IO_STANDARD assignments for a signal (edits .qsf directly).

    Args:
        project_path: Path to .qpf file or project directory
        pin_name: Signal/port name whose pin assignment should be removed
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    qsf_path = find_qsf(proj_dir, revision)
    if not qsf_path:
        return j({"error": f"No .qsf file found in {proj_dir}"})
    text = Path(qsf_path).read_text(errors="replace")
    new_lines, removed = [], 0
    escaped = re.escape(pin_name)
    pat = re.compile(rf'-to\s+(?:{escaped}|"{escaped}"|\{{{escaped}\}})(?:\s|$)')
    for line in text.splitlines():
        s = line.strip()
        if (s.startswith("set_location_assignment") or s.startswith("set_instance_assignment")) \
                and pat.search(s):
            removed += 1
        else:
            new_lines.append(line)
    if removed:
        Path(qsf_path).write_text("\n".join(new_lines) + "\n")
    return j({"removed": removed > 0, "lines_removed": removed, "pin": pin_name})


@mcp.tool()
def get_global_assignments(project_path: str) -> str:
    """Get all global assignments from a project's .qsf settings file.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    qsf_path = find_qsf(proj_dir, revision)
    if not qsf_path:
        return j({"error": f"No .qsf file found in {proj_dir}"})
    assignments = parse_qsf(qsf_path)
    # Group multi-value assignments (e.g. multiple source files under same key)
    by_name: dict = {}
    for a in assignments:
        nm = a["name"]
        by_name.setdefault(nm, []).append(a["value"])
    # Flatten single-value ones for readability
    simplified = {k: (v[0] if len(v) == 1 else v) for k, v in by_name.items()}
    return j({"assignments": simplified, "total": len(assignments), "qsf": qsf_path})


@mcp.tool()
def set_global_assignment(project_path: str, name: str, value: str) -> str:
    """Set a global assignment in a project (e.g. DEVICE, TOP_LEVEL_ENTITY, SDC_FILE).

    Args:
        project_path: Path to .qpf file or project directory
        name: Assignment name e.g. DEVICE, SDC_FILE
        value: Assignment value
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    tcl = textwrap.dedent(f"""\
        package require ::quartus::project
        project_open -revision {{{revision}}} {{{qpf}}}
        set_global_assignment -name {{{name}}} {{{value}}}
        export_assignments
        project_close
        puts "GLOBAL_SET"
    """)
    r = run_tcl(tcl, cwd=proj_dir)
    return j({"set": "GLOBAL_SET" in r["stdout"], "name": name, "value": value,
              "stdout": r["stdout"][-300:]})


# ---------------------------------------------------------------------------
# 5. Programmer / JTAG
# ---------------------------------------------------------------------------

@mcp.tool()
def detect_jtag_devices() -> str:
    """Detect JTAG-connected devices using jtagconfig or quartus_pgm."""
    jtagconfig = str(Path(QUARTUS_BIN) / "jtagconfig.exe")
    if Path(jtagconfig).exists():
        r = run_quartus([jtagconfig], timeout=30)
    else:
        r = run_quartus([QUARTUS_PGM, "--auto", "--list"], timeout=30)
    return j({"output": r["stdout"], "stderr": r["stderr"], "success": r["success"]})


@mcp.tool()
def get_programmer_cables() -> str:
    """List available programming cables (USB-Blaster, etc.)."""
    r = run_quartus([QUARTUS_PGM, "--list"], timeout=30)
    lines = [l.strip() for l in r["stdout"].splitlines() if l.strip()]
    return j({"cables": lines, "raw_output": r["stdout"]})


@mcp.tool()
def program_device(project_path: str, cable: str = "USB-Blaster",
                   device_index: int = 1, file_path: str = "",
                   mode: str = "JTAG", operation: str = "p") -> str:
    """Program an FPGA/flash. By default uses the most recently compiled .sof via JTAG.

    Args:
        project_path: Path to .qpf file or project directory
        cable: Cable name from get_programmer_cables (default: USB-Blaster)
        device_index: JTAG chain device index, 1-based (default: 1; ignored in AS mode)
        file_path: Programming file to use (.sof, .pof, .jic). Default: newest .sof
        mode: 'JTAG' or 'AS' (Active Serial, for .pof to EPCS config flash)
        operation: quartus_pgm operation, e.g. 'p' (program), 'pv' (program+verify),
                   'v' (verify), 'r' (erase)
    """
    try:
        _, proj_dir, _ = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    if file_path:
        if not Path(file_path).exists():
            return j({"error": f"Programming file not found: {file_path}"})
        prog = file_path
    else:
        sof_files = sorted(Path(proj_dir).glob("**/*.sof"),
                           key=lambda f: f.stat().st_mtime, reverse=True)
        if not sof_files:
            return j({"error": "No .sof file found. Run compile_project first."})
        prog = str(sof_files[0])
    mode = mode.upper()
    if mode not in ("JTAG", "AS"):
        return j({"error": "mode must be 'JTAG' or 'AS'"})
    if not re.fullmatch(r"[pvrbe]+", operation):
        return j({"error": f"Invalid operation '{operation}'"})
    op = f"{operation};{prog}" + (f"@{device_index}" if mode == "JTAG" else "")
    r = run_quartus([QUARTUS_PGM, "-c", cable, "-m", mode, "-o", op],
                    cwd=proj_dir, timeout=300)
    return j({"success": r["success"], "file": prog, "cable": cable, "mode": mode,
              "operation": operation, "device_index": device_index,
              "stdout": truncate(r["stdout"], 4000), "stderr": r["stderr"][-2000:]})


@mcp.tool()
def convert_programming_file(input_file: str, output_file: str,
                             device: str = "", options: str = "") -> str:
    """Convert programming files with quartus_cpf (e.g. .sof -> .rbf / .pof / .jic / .ttf).
    Output type is taken from output_file's extension. For .pof/.jic a configuration
    device (e.g. EPCS16, EPCS64) is required.

    Args:
        input_file: Source file, typically a .sof
        output_file: Destination file (.rbf, .pof, .jic, .ttf, .hex ...)
        device: Configuration device for .pof/.jic, e.g. 'EPCS16'
        options: Optional extra quartus_cpf option string, e.g. '--option=bitstream_compression=on'
    """
    if not Path(input_file).exists():
        return j({"error": f"Input file not found: {input_file}"})
    ext = Path(output_file).suffix.lower()
    cwd = str(Path(input_file).parent)
    if ext in (".pof", ".jic"):
        if not device:
            return j({"error": f"'device' (e.g. EPCS16) is required for {ext} output"})
        cmd = [QUARTUS_CPF, "-c", "-d", device, input_file, output_file]
    else:
        cmd = [QUARTUS_CPF, "-c", input_file, output_file]
    if options:
        cmd[1:1] = options.split()
    r = run_quartus(cmd, cwd=cwd, timeout=180)
    return j({"success": r["success"] and Path(output_file).exists(),
              "output_file": output_file, "command": " ".join(cmd[1:]),
              "stdout": truncate(r["stdout"], 3000), "stderr": r["stderr"][-1500:]})


# ---------------------------------------------------------------------------
# 6. Reports & Analysis
# ---------------------------------------------------------------------------

@mcp.tool()
def get_flow_summary(project_path: str) -> str:
    """Read the full compilation flow summary report (.flow.rpt).

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        _, proj_dir, _ = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    rpts = sorted(Path(proj_dir).glob("*.flow.rpt"),
                  key=lambda f: f.stat().st_mtime, reverse=True)
    if not rpts:
        return j({"error": "No .flow.rpt found. Run compile_project first."})
    text = rpts[0].read_text(errors="replace")
    # Extract the summary section (first ~100 lines usually contain it)
    summary_lines, capture = [], False
    for line in text.splitlines():
        if "Flow Summary" in line or "Flow Status" in line:
            capture = True
        if capture:
            summary_lines.append(line)
            if len(summary_lines) > 100:
                break
    return j({"file": str(rpts[0]),
              "summary": "\n".join(summary_lines),
              "total_lines": len(text.splitlines())})


@mcp.tool()
def get_resource_usage(project_path: str) -> str:
    """Get FPGA resource utilization (LEs, registers, memory, pins) from compilation reports.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        _, proj_dir, _ = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    resources: dict = {}
    for pattern in ("*.fit.rpt", "*.map.rpt"):
        rpts = sorted(Path(proj_dir).glob(pattern),
                      key=lambda f: f.stat().st_mtime, reverse=True)
        if not rpts:
            continue
        text = rpts[0].read_text(errors="replace")
        in_section = False
        for line in text.splitlines():
            if "Resource Usage Summary" in line or "Total logic elements" in line:
                in_section = True
            if in_section and ";" in line:
                parts = [p.strip() for p in line.split(";")]
                if len(parts) >= 3 and parts[1] and parts[2]:
                    resources[parts[1]] = parts[2]
            if in_section and not line.strip() and resources:
                break
        if resources:
            return j({"resources": resources, "source": str(rpts[0])})
    return j({"resources": resources, "note": "No fit or map report found"})


@mcp.tool()
def read_report_file(project_path: str, report_type: str = "flow") -> str:
    """Read a specific Quartus compilation report file.

    Args:
        project_path: Path to .qpf file or project directory
        report_type: One of: 'flow', 'map', 'fit', 'asm', 'sta', 'pow'
    """
    try:
        _, proj_dir, _ = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    pattern_map = {
        "flow": "*.flow.rpt", "map": "*.map.rpt", "fit": "*.fit.rpt",
        "asm": "*.asm.rpt",   "sta": "*.sta.summary", "pow": "*.pow.rpt",
    }
    pattern = pattern_map.get(report_type, f"*.{report_type}.rpt")
    rpts = sorted(Path(proj_dir).glob(pattern),
                  key=lambda f: f.stat().st_mtime, reverse=True)
    if not rpts:
        return j({"error": f"No {report_type} report found in {proj_dir}"})
    text = rpts[0].read_text(errors="replace")
    return j({"file": str(rpts[0]),
              "content": text[:12000],
              "total_chars": len(text),
              "note": "content truncated to 12000 chars" if len(text) > 12000 else ""})


@mcp.tool()
def get_power_report(project_path: str) -> str:
    """Run power analysis (quartus_pow) and return the power estimate report.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    r = run_quartus([QUARTUS_POW, revision], cwd=proj_dir, timeout=180)
    pow_rpts = sorted(Path(proj_dir).glob("*.pow.rpt"),
                      key=lambda f: f.stat().st_mtime, reverse=True)
    report = (pow_rpts[0].read_text(errors="replace")[:5000]
              if pow_rpts else r["stdout"][-3000:])
    return j({"success": r["success"], "report": report})


@mcp.tool()
def run_design_rule_check(project_path: str) -> str:
    """Run the Design Rule Check (quartus_drc) on a compiled project.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    r = run_quartus([QUARTUS_DRC, revision], cwd=proj_dir, timeout=120)
    violations = [l.strip() for l in r["stdout"].splitlines()
                  if "Violation" in l or re.match(r'\s*Error', l)]
    return j({"success": r["success"], "violations": violations,
              "stdout": r["stdout"][-2000:]})


# ---------------------------------------------------------------------------
# 7. File Management (QSF-based — no Tcl needed for reads)
# ---------------------------------------------------------------------------

@mcp.tool()
def list_project_files(project_path: str) -> str:
    """List all source files registered in a project's .qsf settings file.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    qsf_path = find_qsf(proj_dir, revision)
    if not qsf_path:
        return j({"error": f"No .qsf file found in {proj_dir}"})
    assignments = parse_qsf(qsf_path)
    files = [{"type": a["name"], "path": a["value"]}
             for a in assignments if a["name"].endswith("_FILE")]
    return j({"files": files, "count": len(files), "qsf": qsf_path})


@mcp.tool()
def add_file_to_project(project_path: str, file_path: str,
                        file_type: str = "SYSTEMVERILOG_FILE") -> str:
    """Add a source file to the project (.qsf) via Quartus Tcl.
    file_type: VERILOG_FILE, VHDL_FILE, SYSTEMVERILOG_FILE, SDC_FILE, MIF_FILE, etc.

    Args:
        project_path: Path to .qpf file or project directory
        file_path: Absolute or relative path to the source file to add
        file_type: Quartus file type assignment name (default: SYSTEMVERILOG_FILE)
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    tcl = textwrap.dedent(f"""\
        package require ::quartus::project
        project_open -revision {{{revision}}} {{{qpf}}}
        set_global_assignment -name {file_type} {{{file_path}}}
        export_assignments
        project_close
        puts "FILE_ADDED"
    """)
    r = run_tcl(tcl, cwd=proj_dir)
    return j({"added": "FILE_ADDED" in r["stdout"], "file": file_path,
              "type": file_type, "stdout": r["stdout"][-300:]})


@mcp.tool()
def remove_file_from_project(project_path: str, file_path: str) -> str:
    """Remove a source file from the project by editing the .qsf directly.

    Args:
        project_path: Path to .qpf file or project directory
        file_path: Path of the file to remove (as listed in the .qsf)
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    qsf_path = find_qsf(proj_dir, revision)
    if not qsf_path:
        return j({"error": f"No .qsf file found in {proj_dir}"})
    norm_target = file_path.replace("\\", "/").lower()
    text = Path(qsf_path).read_text(errors="replace")
    new_lines, removed = [], 0
    for line in text.splitlines():
        m = re.match(rf'\s*set_global_assignment\s+-name\s+\S+_FILE\s+({_TOKEN})', line)
        if m and _unquote(m.group(1)).replace("\\", "/").lower() == norm_target:
            removed += 1
        else:
            new_lines.append(line)
    if removed:
        Path(qsf_path).write_text("\n".join(new_lines) + "\n")
    return j({"removed": removed > 0, "lines_removed": removed, "file": file_path})


@mcp.tool()
def read_qsf(project_path: str) -> str:
    """Read and return the raw content of a project's .qsf settings file.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    qsf_path = find_qsf(proj_dir, revision)
    if not qsf_path:
        return j({"error": f"No .qsf found in {proj_dir}"})
    text = Path(qsf_path).read_text(errors="replace")
    return j({"qsf_path": qsf_path, "content": text, "lines": len(text.splitlines())})


# ---------------------------------------------------------------------------
# 8. Tcl Execution
# ---------------------------------------------------------------------------

@mcp.tool()
def run_tcl_script(script_path: str, project_path: str = "") -> str:
    """Execute an existing Tcl script file through quartus_sh -t.

    Args:
        script_path: Absolute path to the .tcl script file
        project_path: Optional project directory for working directory context
    """
    if not Path(script_path).exists():
        return j({"error": f"Script not found: {script_path}"})
    cwd = DEFAULT_PROJECT_DIR
    if project_path:
        try:
            _, cwd, _ = resolve_project(project_path)
        except ValueError:
            if Path(project_path).is_dir():
                cwd = project_path
    r = run_quartus([QUARTUS_SH, "-t", script_path], cwd=cwd, timeout=300)
    return j({"success": r["success"],
              "stdout": truncate(r["stdout"], 6000),
              "stderr": r["stderr"][-2000:]})


@mcp.tool()
def execute_tcl_command(tcl_code: str, project_path: str = "") -> str:
    """Execute arbitrary inline Tcl code through quartus_sh -t.
    Load packages as needed, e.g.: package require ::quartus::project

    Args:
        tcl_code: The Tcl code to execute
        project_path: Optional project path for working directory context
    """
    cwd = DEFAULT_PROJECT_DIR
    if project_path:
        try:
            _, cwd, _ = resolve_project(project_path)
        except ValueError:
            if Path(project_path).is_dir():
                cwd = project_path
    r = run_tcl(tcl_code, cwd=cwd, timeout=120)
    return j({"success": r["success"],
              "stdout": truncate(r["stdout"], 6000),
              "stderr": r["stderr"][-2000:]})


# ---------------------------------------------------------------------------
# 9. Project open / revisions
# ---------------------------------------------------------------------------

@mcp.tool()
def open_project(project_path: str) -> str:
    """Verify an existing project can be opened and return its key settings.
    (Server is stateless: this validates the project; pass project_path to later tools.)

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    qsf_path = find_qsf(proj_dir, revision)
    info: dict = {"opened": qsf_path is not None, "qpf": qpf, "directory": proj_dir,
                  "revision": revision, "qsf": qsf_path}
    if qsf_path:
        for a in parse_qsf(qsf_path):
            if a["name"] in ("FAMILY", "DEVICE", "TOP_LEVEL_ENTITY"):
                info[a["name"].lower()] = a["value"]
    else:
        info["error"] = f"No .qsf for revision '{revision}' in {proj_dir}"
    return j(info)


@mcp.tool()
def list_revisions(project_path: str) -> str:
    """List all revisions of a project and the current one.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    tcl = textwrap.dedent(f"""\
        package require ::quartus::project
        project_open -revision {{{revision}}} {{{qpf}}}
        foreach r [get_project_revisions {{{qpf}}}] {{ puts "REV:$r" }}
        project_close
    """)
    r = run_tcl(tcl, cwd=proj_dir)
    revs = [l[4:] for l in r["stdout"].splitlines() if l.startswith("REV:")]
    return j({"current": revision, "revisions": revs, "success": bool(revs),
              "stderr": r["stderr"][-500:] if not revs else ""})


@mcp.tool()
def create_revision(project_path: str, name: str, based_on: str = "",
                    set_current: bool = True) -> str:
    """Create a new project revision (a copy of settings you can modify independently).

    Args:
        project_path: Path to .qpf file or project directory
        name: New revision name
        based_on: Existing revision to copy (default: current revision)
        set_current: Make the new revision the current one (default True)
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    base = based_on or revision
    tcl = textwrap.dedent(f"""\
        package require ::quartus::project
        project_open -revision {{{revision}}} {{{qpf}}}
        create_revision {{{name}}} -based_on {{{base}}} {"-set_current" if set_current else ""}
        project_close
        puts "REV_CREATED"
    """)
    r = run_tcl(tcl, cwd=proj_dir)
    return j({"created": "REV_CREATED" in r["stdout"], "name": name, "based_on": base,
              "set_current": set_current, "stderr": r["stderr"][-800:]})


@mcp.tool()
def set_current_revision(project_path: str, name: str) -> str:
    """Make an existing revision the project's current revision.

    Args:
        project_path: Path to .qpf file or project directory
        name: Revision name
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    tcl = textwrap.dedent(f"""\
        package require ::quartus::project
        project_open -revision {{{revision}}} {{{qpf}}}
        set_current_revision {{{name}}}
        project_close
        puts "REV_SET"
    """)
    r = run_tcl(tcl, cwd=proj_dir)
    return j({"set": "REV_SET" in r["stdout"], "current": name, "stderr": r["stderr"][-800:]})


# ---------------------------------------------------------------------------
# 10. Instance assignments & bulk pins
# ---------------------------------------------------------------------------

@mcp.tool()
def get_instance_assignments(project_path: str, name_filter: str = "") -> str:
    """List set_instance_assignment entries (IO_STANDARD, WEAK_PULL_UP_RESISTOR,
    CURRENT_STRENGTH_NEW, ...) from the .qsf.

    Args:
        project_path: Path to .qpf file or project directory
        name_filter: Only return assignments whose name contains this text (case-insensitive)
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    qsf_path = find_qsf(proj_dir, revision)
    if not qsf_path:
        return j({"error": f"No .qsf file found in {proj_dir}"})
    items = parse_qsf_instances(qsf_path)
    if name_filter:
        items = [a for a in items if name_filter.lower() in a["name"].lower()]
    return j({"assignments": items, "count": len(items), "qsf": qsf_path})


@mcp.tool()
def set_instance_assignment(project_path: str, name: str, value: str, to: str,
                            from_node: str = "") -> str:
    """Set an instance assignment, e.g. name='WEAK_PULL_UP_RESISTOR' value='ON' to='key[0]'.

    Args:
        project_path: Path to .qpf file or project directory
        name: Assignment name (IO_STANDARD, WEAK_PULL_UP_RESISTOR, CURRENT_STRENGTH_NEW, ...)
        value: Assignment value
        to: Target node/pin name
        from_node: Optional source node (for point-to-point assignments)
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
        frm = f" -from {tcl_brace(from_node)}" if from_node else ""
        line = f"set_instance_assignment -name {name} {tcl_brace(value)}{frm} -to {tcl_brace(to)}"
    except ValueError as e:
        return j({"error": str(e)})
    tcl = textwrap.dedent(f"""\
        package require ::quartus::project
        project_open -revision {{{revision}}} {{{qpf}}}
        {line}
        export_assignments
        project_close
        puts "INST_SET"
    """)
    r = run_tcl(tcl, cwd=proj_dir)
    return j({"set": "INST_SET" in r["stdout"], "name": name, "value": value, "to": to,
              "from": from_node, "stderr": r["stderr"][-800:]})


@mcp.tool()
def import_pin_assignments(project_path: str, pins: Optional[list[dict]] = None,
                           csv_path: str = "") -> str:
    """Assign many pins in one Quartus session. Provide either `pins` or a `csv_path`.
    Each pin: {"signal": "LEDR[0]", "location": "PIN_G19", "io_standard": "2.5 V"}.
    CSV columns: signal,location[,io_standard] (header row required).

    Args:
        project_path: Path to .qpf file or project directory
        pins: List of pin dicts
        csv_path: Path to a CSV file with signal,location,io_standard columns
    """
    import csv
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    entries = list(pins or [])
    if csv_path:
        try:
            with open(csv_path, newline="") as f:
                for row in csv.DictReader(f):
                    row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
                    entries.append(row)
        except OSError as e:
            return j({"error": f"Cannot read CSV: {e}"})
    if not entries:
        return j({"error": "No pins given (use pins or csv_path)"})
    lines, bad = [], []
    for p in entries:
        sig, loc = p.get("signal", ""), p.get("location", "")
        if not sig or not loc:
            bad.append(p)
            continue
        if not loc.upper().startswith("PIN_"):
            loc = "PIN_" + loc
        try:
            lines.append(f"set_location_assignment {loc} -to {tcl_brace(sig)}")
            if p.get("io_standard"):
                lines.append(f"set_instance_assignment -name IO_STANDARD "
                             f"{tcl_brace(p['io_standard'])} -to {tcl_brace(sig)}")
        except ValueError:
            bad.append(p)
    body = "\n".join(lines)
    tcl = (f"package require ::quartus::project\n"
           f"project_open -revision {{{revision}}} {{{qpf}}}\n{body}\n"
           f"export_assignments\nproject_close\nputs \"PINS_IMPORTED\"\n")
    r = run_tcl(tcl, cwd=proj_dir)
    return j({"imported": "PINS_IMPORTED" in r["stdout"],
              "count": len(entries) - len(bad), "skipped": bad,
              "stderr": r["stderr"][-800:]})


@mcp.tool()
def export_pin_assignments(project_path: str, output_csv: str) -> str:
    """Export pin locations (with IO_STANDARD where set) to a CSV file.

    Args:
        project_path: Path to .qpf file or project directory
        output_csv: Destination CSV path
    """
    import csv
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    qsf_path = find_qsf(proj_dir, revision)
    if not qsf_path:
        return j({"error": f"No .qsf file found in {proj_dir}"})
    io = {a["to"]: a["value"] for a in parse_qsf_instances(qsf_path)
          if a["name"] == "IO_STANDARD"}
    pins = parse_qsf_pins(qsf_path)
    with open(output_csv, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["signal", "location", "io_standard"])
        for p in pins:
            sig = _unquote(p["signal"])
            w.writerow([sig, p["location"], io.get(sig, "")])
    return j({"exported": True, "count": len(pins), "output_csv": output_csv})


# ---------------------------------------------------------------------------
# 11. SDC / timing
# ---------------------------------------------------------------------------

@mcp.tool()
def create_sdc_file(project_path: str, clocks: list[dict], derive_pll_clocks: bool = True,
                    derive_clock_uncertainty: bool = True, extra_constraints: str = "",
                    overwrite: bool = False) -> str:
    """Write a Synopsys Design Constraints (.sdc) file and register it as SDC_FILE.
    Each clock: {"name": "clk50", "port": "CLOCK_50", "period_ns": 20.0}.

    Args:
        project_path: Path to .qpf file or project directory
        clocks: List of clock definitions
        derive_pll_clocks: Add derive_pll_clocks (default True)
        derive_clock_uncertainty: Add derive_clock_uncertainty (default True)
        extra_constraints: Additional raw SDC lines appended at the end
        overwrite: Overwrite an existing <revision>.sdc (default False)
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    sdc = Path(proj_dir) / f"{revision}.sdc"
    if sdc.exists() and not overwrite:
        return j({"error": f"{sdc} exists. Pass overwrite=true to replace it.",
                  "existing_content": sdc.read_text(errors="replace")[:3000]})
    out = [f"# Generated by quartus-mcp for revision {revision}", ""]
    for c in clocks:
        try:
            name, port, period = c["name"], c["port"], float(c["period_ns"])
        except (KeyError, ValueError, TypeError):
            return j({"error": f"Bad clock entry {c}; need name, port, period_ns"})
        out.append(f"create_clock -name {{{name}}} -period {period:g} [get_ports {{{port}}}]")
    out.append("")
    if derive_pll_clocks:
        out.append("derive_pll_clocks")
    if derive_clock_uncertainty:
        out.append("derive_clock_uncertainty")
    if extra_constraints:
        out += ["", extra_constraints.strip()]
    sdc.write_text("\n".join(out) + "\n")
    # Register in QSF unless already there
    qsf_path = find_qsf(proj_dir, revision)
    registered = False
    if qsf_path:
        already = any(a["name"] == "SDC_FILE" and Path(a["value"]).name == sdc.name
                      for a in parse_qsf(qsf_path))
        if not already:
            r = run_tcl(textwrap.dedent(f"""\
                package require ::quartus::project
                project_open -revision {{{revision}}} {{{qpf}}}
                set_global_assignment -name SDC_FILE {{{sdc.name}}}
                export_assignments
                project_close
                puts "SDC_REG"
            """), cwd=proj_dir)
            registered = "SDC_REG" in r["stdout"]
        else:
            registered = True
    return j({"sdc_file": str(sdc), "registered_in_qsf": registered,
              "content": "\n".join(out)})


@mcp.tool()
def get_fmax_summary(project_path: str) -> str:
    """Return the Fmax Summary tables (per timing corner) from the latest .sta.rpt.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        _, proj_dir, _ = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    rpt = latest(proj_dir, "*.sta.rpt")
    if not rpt:
        return j({"error": "No .sta.rpt found. Run run_timing_analysis first."})
    tables = parse_rpt_tables(rpt.read_text(errors="replace"), "Fmax Summary")
    return j({"file": str(rpt), "tables": tables,
              "note": "" if tables else "No Fmax table found (are clocks constrained?)"})


@mcp.tool()
def get_worst_slack(project_path: str) -> str:
    """Compute setup/hold worst slack and TNS per clock domain using quartus_sta.
    Negative slack = timing violation.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    tcl = textwrap.dedent(f"""\
        project_open -revision {{{revision}}} {{{qpf}}}
        create_timing_netlist
        read_sdc
        update_timing_netlist
        foreach analysis {{setup hold recovery removal}} {{
            foreach d [get_clock_domain_info -$analysis] {{
                puts "DOM:$analysis:[lindex $d 0]:[lindex $d 1]:[lindex $d 2]"
            }}
        }}
        delete_timing_netlist
        project_close
    """)
    r = run_sta_tcl(tcl, cwd=proj_dir)
    domains = []
    for l in r["stdout"].splitlines():
        if l.startswith("DOM:"):
            parts = l.split(":", 4)
            if len(parts) == 5:
                domains.append({"analysis": parts[1], "clock": parts[2],
                                "slack_ns": parts[3], "tns_ns": parts[4]})
    failing = []
    for d in domains:
        try:
            if float(d["slack_ns"]) < 0:
                failing.append(d)
        except ValueError:
            pass
    return j({"domains": domains, "failing": failing, "timing_met": bool(domains) and not failing,
              "stderr": r["stderr"][-800:] if not domains else "",
              "raw_output": "" if domains else truncate(r["stdout"], 2000)})


@mcp.tool()
def report_unconstrained_paths(project_path: str) -> str:
    """Report unconstrained clocks, ports and paths (report_ucp) via quartus_sta.

    Args:
        project_path: Path to .qpf file or project directory
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    tcl = textwrap.dedent(f"""\
        project_open -revision {{{revision}}} {{{qpf}}}
        create_timing_netlist
        read_sdc
        update_timing_netlist
        report_ucp -stdout
        delete_timing_netlist
        project_close
    """)
    r = run_sta_tcl(tcl, cwd=proj_dir)
    return j({"success": r["success"], "report": truncate(r["stdout"], 6000),
              "stderr": r["stderr"][-800:]})


# ---------------------------------------------------------------------------
# 12. Generic report panels
# ---------------------------------------------------------------------------

@mcp.tool()
def get_report_panel(project_path: str, panel_name: str = "", max_rows: int = 200) -> str:
    """Read any compilation report panel through the ::quartus::report API.
    With panel_name empty, lists all panel names. Otherwise returns rows of the first
    panel whose name contains panel_name (case-insensitive), e.g. 'Resource Usage Summary'.

    Args:
        project_path: Path to .qpf file or project directory
        panel_name: Full or partial panel name ('' to list panels)
        max_rows: Maximum rows to return (default 200)
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
        pat = tcl_brace(f"*{panel_name}*")
    except ValueError as e:
        return j({"error": str(e)})
    if not panel_name:
        body = 'foreach n [get_report_panel_names] { puts "PANEL:$n" }'
    else:
        body = textwrap.dedent(f"""\
            set found ""
            foreach n [get_report_panel_names] {{
                if {{[string match -nocase {pat} $n]}} {{ set found $n; break }}
            }}
            if {{$found eq ""}} {{ puts "NOTFOUND" }} else {{
                puts "NAME:$found"
                set id [get_report_panel_id $found]
                set n [get_number_of_rows -id $id]
                for {{set i 0}} {{$i < $n && $i < {int(max_rows)}}} {{incr i}} {{
                    puts "ROW:[join [get_report_panel_row -row $i -id $id] "\\t"]"
                }}
                puts "TOTAL:$n"
            }}""")
    tcl = (f"package require ::quartus::project\npackage require ::quartus::report\n"
           f"project_open -revision {{{revision}}} {{{qpf}}}\nload_report\n{body}\n"
           f"unload_report\nproject_close\n")
    r = run_tcl(tcl, cwd=proj_dir)
    out = r["stdout"].splitlines()
    if not panel_name:
        panels = [l[6:] for l in out if l.startswith("PANEL:")]
        return j({"panels": panels, "count": len(panels),
                  "stderr": r["stderr"][-800:] if not panels else ""})
    if "NOTFOUND" in out:
        return j({"error": f"No panel matching '{panel_name}'. Call with panel_name='' to list."})
    rows = [l[4:].split("\t") for l in out if l.startswith("ROW:")]
    name = next((l[5:] for l in out if l.startswith("NAME:")), "")
    total = next((l[6:] for l in out if l.startswith("TOTAL:")), "")
    if rows:
        header, data = rows[0], rows[1:]
        data = [dict(zip(header, row)) if len(row) == len(header) else row for row in data]
    else:
        header, data = [], []
    return j({"panel": name, "header": header, "rows": data, "total_rows": total,
              "stderr": r["stderr"][-800:] if not rows else ""})


# ---------------------------------------------------------------------------
# 13. Simulation
# ---------------------------------------------------------------------------

@mcp.tool()
def generate_simulation_netlist(project_path: str, tool: str = "modelsim_oem",
                                language: str = "verilog") -> str:
    """Write a gate-level simulation netlist with quartus_eda (run after fitting).
    Output goes to simulation/<tool>/ in the project directory.

    Args:
        project_path: Path to .qpf file or project directory
        tool: EDA tool id: 'modelsim_oem' (ModelSim-Altera), 'modelsim', 'questasim', ...
        language: 'verilog' or 'vhdl'
    """
    try:
        qpf, proj_dir, revision = resolve_project(project_path)
    except ValueError as e:
        return j({"error": str(e)})
    language = language.lower()
    if language not in ("verilog", "vhdl"):
        return j({"error": "language must be 'verilog' or 'vhdl'"})
    r = run_quartus([QUARTUS_EDA, revision, "--simulation", f"--tool={tool}",
                     f"--format={language}"], cwd=proj_dir, timeout=300)
    ext = "*.vo" if language == "verilog" else "*.vho"
    netlists = [str(f) for f in Path(proj_dir).glob(f"simulation/**/{ext}")]
    sdo = [str(f) for f in Path(proj_dir).glob("simulation/**/*.sdo")]
    return j({"success": r["success"], "netlists": netlists, "sdo_files": sdo,
              "stdout": truncate(r["stdout"], 3000), "stderr": r["stderr"][-1000:]})


@mcp.tool()
def run_rtl_simulation(work_dir: str, testbench_top: str, files: list[str],
                       run_time: str = "-all", timeout: int = 300) -> str:
    """Compile HDL sources + testbench and run them in ModelSim-Altera (command-line, no GUI).
    Returns the simulation transcript ($display output, assertion errors, etc.).

    Args:
        work_dir: Directory where the 'work' library and transcript are created
        testbench_top: Top-level testbench module/entity name
        files: HDL files to compile in order (.v/.sv -> vlog, .vhd/.vhdl -> vcom)
        run_time: Simulation time, e.g. '1us', '500 ns', or '-all' (until $finish)
        timeout: Max seconds (default 300)
    """
    exe = ".exe" if os.name == "nt" else ""
    vlib, vlog, vcom, vsim = (str(Path(MODELSIM_BIN) / f"{t}{exe}")
                              for t in ("vlib", "vlog", "vcom", "vsim"))
    if not Path(vsim).exists():
        return j({"error": f"ModelSim not found at {MODELSIM_BIN}. Set MODELSIM_BIN env var."})
    os.makedirs(work_dir, exist_ok=True)
    log_out = []
    r = run_quartus([vlib, "work"], cwd=work_dir, timeout=60)
    log_out.append(r["stdout"] + r["stderr"])
    for f in files:
        suffix = Path(f).suffix.lower()
        if suffix in (".vhd", ".vhdl"):
            cmd = [vcom, "-work", "work", f]
        elif suffix == ".sv":
            cmd = [vlog, "-sv", "-work", "work", f]
        else:
            cmd = [vlog, "-work", "work", f]
        r = run_quartus(cmd, cwd=work_dir, timeout=120)
        log_out.append(r["stdout"] + r["stderr"])
        if not r["success"]:
            return j({"stage": "compile", "file": f, "success": False,
                      "output": truncate("\n".join(log_out), 6000)})
    do = f"run {run_time}; quit -f"
    r = run_quartus([vsim, "-c", "-do", do, f"work.{testbench_top}"],
                    cwd=work_dir, timeout=timeout)
    out = r["stdout"] + r["stderr"]
    errors = [l.strip() for l in out.splitlines() if l.startswith("# ** Error") or
              l.startswith("# ** Fatal")]
    return j({"stage": "simulate", "success": r["success"] and not errors,
              "errors": errors, "transcript": truncate(out, 8000)})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    log.info("Quartus II 13.1 MCP Server starting")
    log.info("Python: %s", sys.version.split()[0])
    log.info("Quartus bin: %s", QUARTUS_BIN)
    log.info("quartus_sh exists: %s", Path(QUARTUS_SH).exists())
    log.info("Default project dir: %s", DEFAULT_PROJECT_DIR)
    mcp.run()
