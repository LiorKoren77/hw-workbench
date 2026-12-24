import json
import re
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path

from pydantic import Field, TypeAdapter, ValidationError

from app.adapters.base import USER_ONLY, ToolAdapter, ToolParams
from app.agent.policy import PolicyError, check_hdl_source
from app.models import (
    Diagnostic,
    ProtocolSpec,
    SoCBlock,
    SoCSpec,
    ToolCapability,
    ToolRunResult,
)
from app.services.sandbox import SandboxError, resolve_in_workspace
from app.services.tool_jail import read_beneath, write_beneath

IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SIZE_RE = re.compile(r"^(\d+)\s*(B|KB|MB|GB)?$", re.IGNORECASE)
SIZE_MULT = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}
MAX_SPEC_BYTES = 1024 * 1024  # the path may name any file of the workspace

class SocGeneratorParams(ToolParams):
    spec_path: str = Field(
        default="spec/soc_spec.json",
        description="Relative path to SoC IR JSON",
    )
    protocols_path: str = Field(
        default="spec/protocols.json",
        description="Relative path to bus protocols JSON",
    )
    out_path: str = Field(
        default="rtl/soc_top.sv",
        description="Relative output path for generated SystemVerilog",
    )
    top_module: str = Field(
        default="soc_top",
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        max_length=64,
        description="Name of the generated top-level SystemVerilog module",
    )
    allow_unbridged_cdc: bool = Field(
        default=False,
        description="Generate even if a connection joins blocks on different clocks. The two clock "
        "domains are then wired together without a bridge, which is not safe in hardware.",
        json_schema_extra=USER_ONLY,
    )
    allow_missing_modules: bool = Field(
        default=False,
        description="Generate even if a block has no `module`. Such a block is left out of the RTL, "
        "and what is connected to it is wired to nothing.",
        json_schema_extra=USER_ONLY,
    )


def _describe(exc: ValueError) -> str:
    """What is wrong with a file of spec/, in one line."""
    if not isinstance(exc, ValidationError):
        return str(exc)
    problems = []
    for e in exc.errors(include_url=False):
        where = ".".join(str(part) for part in e["loc"]) or "the file"
        problems.append(f"{where}: " + ("unknown field" if e["type"] == "extra_forbidden" else e["msg"]))
    more = f"; and {len(problems) - 8} more" if len(problems) > 8 else ""
    return "; ".join(problems[:8]) + more


class SocGeneratorAdapter(ToolAdapter):
    tool_id = "soc_generator"
    display_name = "SoC Generator"
    capability = ToolCapability.GENERATOR
    params_model = SocGeneratorParams

    async def run(
        self, run_id: str, workspace_dir: str, params: dict
    ) -> AsyncIterator[str | ToolRunResult]:
        cfg = SocGeneratorParams.model_validate(params)
        root = Path(workspace_dir).resolve()
        try:
            spec_path = resolve_in_workspace(root, cfg.spec_path)
            protocols_path = resolve_in_workspace(root, cfg.protocols_path)
            out_path = resolve_in_workspace(root, cfg.out_path)
        except SandboxError as exc:
            yield f"[soc-gen] ERROR: {exc}"
            yield self._failed_result(run_id, str(exc))
            return
        if out_path.suffix not in {".sv", ".v"}:
            msg = f"out_path must be a .sv or .v file: {cfg.out_path}"
            yield f"[soc-gen] ERROR: {msg}"
            yield self._failed_result(run_id, msg)
            return

        yield f"[soc-gen] Loading IR from {spec_path.relative_to(root)}..."
        spec, load_err = self._load_spec(root, spec_path)
        if load_err or spec is None:
            yield f"[soc-gen] ERROR: {load_err}"
            yield self._failed_result(run_id, load_err or "Failed to load spec")
            return

        yield f"[soc-gen] Loading protocols from {protocols_path.relative_to(root)}..."
        protocols, proto_err = self._load_protocols(root, protocols_path)
        if proto_err or protocols is None:
            yield f"[soc-gen] ERROR: {proto_err}"
            yield self._failed_result(run_id, proto_err or "Failed to load protocols")
            return

        yield f"[soc-gen] Validating SoC '{spec.name}' ({len(spec.clocks)} clocks, {len(spec.blocks)} blocks)..."
        
        diagnostics = self._validate_spec(
            spec, str(spec_path.relative_to(root)), protocols, cfg.allow_unbridged_cdc, cfg.allow_missing_modules)
        for d in diagnostics:
            yield f"[soc-gen] {d.severity.upper()}: {d.message}"

        errors = [d.message for d in diagnostics if d.severity == "error"]
        crossings = self._clock_crossings(spec)
        left_out = [b.id for b in spec.blocks if not b.module]
        if errors:
            more = f" (and {len(errors) - 3} more)" if len(errors) > 3 else ""
            # What the user can allow, if there is no other error.
            allow = [(found, how) for found, allowed, how in (
                (crossings, cfg.allow_unbridged_cdc, "allow_unbridged_cdc (without a bridge)"),
                (left_out, cfg.allow_missing_modules, "allow_missing_modules (without those blocks)"),
            ) if found and not allowed]
            force = (f" To generate it anyway, the user can set {' and '.join(how for _, how in allow)} in this "
                     "tool's params.") if len(errors) == sum(len(found) for found, _ in allow) else ""
            yield ToolRunResult(
                run_id=run_id,
                tool_id=self.tool_id,
                capability=self.capability,
                status="failed",
                summary=f"Nothing generated: {' '.join(errors[:3])}{more}{force}",
                diagnostics=diagnostics,
            )
            return

        sv_code = self._render_sv(spec, protocols, cfg.top_module)
        # The spec is validated above; scanning the output too means a gap in that
        # validation still cannot put $system, $c or DPI into the generated RTL.
        rel_out = out_path.relative_to(root).as_posix()
        try:
            check_hdl_source(rel_out, sv_code)
        except PolicyError as exc:
            yield f"[soc-gen] ERROR: {exc}"
            yield self._failed_result(run_id, str(exc))
            return
        out_path.parent.mkdir(parents=True, exist_ok=True)
        write_beneath(root, out_path.relative_to(root).as_posix(), sv_code.encode("utf-8"))

        yield f"[soc-gen] Generated {rel_out} ({len(sv_code.splitlines())} lines)."
        if any(b.base_addr for b in spec.blocks):
            yield "[soc-gen] Addresses are only checked for overlaps: the RTL has no address decoder."

        yield ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="passed",
            summary=f"Generated {rel_out} for '{spec.name}'." + (
                f" WITHOUT {len(left_out)} BLOCK(S), which have no module: {', '.join(left_out[:8])}."
                if left_out else "") + (
                f" WITH {len(crossings)} UNBRIDGED CLOCK CROSSING(S), not safe in hardware, and neither lint, "
                f"simulation nor formal checks show it: {'; '.join(list(crossings)[:8])}." if crossings else ""),
            diagnostics=diagnostics,
            artifacts={"rtl": str(out_path)},
        )

    def _load_spec(self, root: Path, spec_path: Path) -> tuple[SoCSpec | None, str | None]:
        if not spec_path.is_file():
            return None, f"Spec file not found: {spec_path}"
        try:
            raw = json.loads(read_beneath(root, spec_path.relative_to(root).as_posix(), MAX_SPEC_BYTES))
            return SoCSpec.model_validate(raw), None
        except ValueError as exc:  # also not JSON, not the schema, or too large
            return None, f"Invalid SoC spec: {_describe(exc)}"

    def _load_protocols(
        self, root: Path, protocols_path: Path
    ) -> tuple[dict[str, ProtocolSpec] | None, str | None]:
        if not protocols_path.is_file():
            return None, f"Protocols file not found: {protocols_path}"
        try:
            raw = json.loads(read_beneath(root, protocols_path.relative_to(root).as_posix(), MAX_SPEC_BYTES))
            if not isinstance(raw, dict):
                return None, "protocols.json must be a JSON object keyed by protocol name."
            bad = [k for k in raw if not IDENT_RE.fullmatch(k)]
            if bad:
                return None, (
                    f"Invalid protocols.json: protocol names must be plain identifiers: {bad[:3]}"
                )
            return TypeAdapter(dict[str, ProtocolSpec]).validate_python(raw), None
        except ValueError as exc:
            return None, f"Invalid protocols.json: {_describe(exc)}"

    @staticmethod
    def _clock_crossings(spec: SoCSpec) -> dict[str, str]:
        """The connections between blocks on different clocks: name -> which blocks and clocks.
        By what is wired: the `bus` of a block is only a label. Names that occur twice are
        errors (_validate_spec), so nothing is generated from what is missing here."""
        clocks = {b.id: b.clock for b in spec.blocks}
        return {
            c.name: f"{c.from_block} ({clocks[c.from_block]}) -> {c.to_block} ({clocks[c.to_block]})"
            for c in spec.connections
            if c.from_block in clocks and c.to_block in clocks and clocks[c.from_block] != clocks[c.to_block]
        }

    def _validate_spec(
        self, spec: SoCSpec, spec_file: str, protocols: dict[str, ProtocolSpec],
        allow_unbridged_cdc: bool = False, allow_missing_modules: bool = False,
    ) -> list[Diagnostic]:
        diags: list[Diagnostic] = []
        valid_clocks = {c.name for c in spec.clocks}
        ranges_by_bus: dict[str, list[tuple[int, int, str]]] = {}

        for what, names in (("Block id", [b.id for b in spec.blocks]),
                            ("Connection name", [c.name for c in spec.connections])):
            for name in sorted(n for n, times in Counter(names).items() if times > 1):
                diags.append(
                    Diagnostic(severity="error", file=spec_file, message=f"{what} '{name}' is used more than once.")
                )

        if not spec.blocks:
            diags.append(Diagnostic(severity="error", file=spec_file, message="The spec has no blocks."))

        # 1. Check modules, clock references and address ranges
        for block in spec.blocks:
            if not block.module:
                diags.append(
                    Diagnostic(
                        severity="warning" if allow_missing_modules else "error",
                        file=spec_file,
                        message=(
                            f"Block '{block.id}' has no 'module', so it is left out of the RTL."
                            if allow_missing_modules else
                            f"Block '{block.id}' has no 'module', so it would be left out of the RTL. "
                            "Name its module, or remove the block and its connections."
                        ),
                    )
                )
            if block.clock not in valid_clocks:
                diags.append(
                    Diagnostic(
                        severity="error",
                        file=spec_file,
                        message=f"Block '{block.id}' references unknown clock '{block.clock}'.",
                    )
                )

            if block.role == "slave":
                addr_range = self._parse_addr_range(block)
                if isinstance(addr_range, str):
                    diags.append(
                        Diagnostic(severity="error", file=spec_file, message=addr_range)
                    )
                else:
                    start, end = addr_range
                    for prev_start, prev_end, prev_id in ranges_by_bus.get(block.bus, []):
                        if start < prev_end and prev_start < end:
                            diags.append(
                                Diagnostic(
                                    severity="error",
                                    file=spec_file,
                                    message=(
                                        f"Address overlap on bus '{block.bus}' "
                                        f"between '{prev_id}' and '{block.id}'."
                                    ),
                                )
                            )
                    ranges_by_bus.setdefault(block.bus, []).append((start, end, block.id))
            elif block.base_addr is not None or block.size is not None:
                diags.append(
                    Diagnostic(
                        severity="error",
                        file=spec_file,
                        message=(
                            f"Block '{block.id}' is a {block.role}, and base_addr and size are only "
                            "used for a slave. Remove them."
                        ),
                    )
                )

        # 2. Connections between clock domains. The generator wires them directly, so signals
        # would be sampled while they change; no other tool here finds that.
        for name, crossing in self._clock_crossings(spec).items():
            diags.append(
                Diagnostic(
                    severity="warning" if allow_unbridged_cdc else "error",
                    file=spec_file,
                    message=(
                        f"Connection '{name}' crosses clock domains without a bridge (CDC): {crossing}. "
                        "This generator has none, and gives a block only one clock."
                        + ("" if allow_unbridged_cdc else " Put both blocks on the same clock.")
                    ),
                )
            )

        diags.extend(self._validate_connections(spec, spec_file, protocols))
        return diags

    def _validate_connections(self, spec: SoCSpec, spec_file: str, protocols: dict[str, ProtocolSpec]) -> list[Diagnostic]:
        diags: list[Diagnostic] = []
        iface_map: dict[tuple[str, str], str] = {}
        connected: set[tuple[str, str]] = set()

        # 1. Validate every block interface's protocol
        for block in spec.blocks:
            for iface in block.interfaces:
                iface_map[(block.id, iface.name)] = iface.protocol
                if iface.protocol not in protocols:
                    diags.append(
                        Diagnostic(
                            severity="error",
                            file=spec_file,
                            message=(
                                f"Interface '{block.id}.{iface.name}' uses unknown "
                                f"protocol '{iface.protocol}'. Valid: {list(protocols)}."
                            ),
                        )
                    )

        # 2. Validate every connection's protocol and endpoints
        used_by: dict[tuple[str, str], str] = {}
        for conn in spec.connections:
            for block_id, if_name in (
                (conn.from_block, conn.from_if),
                (conn.to_block, conn.to_if),
            ):
                prev = used_by.setdefault((block_id, if_name), conn.name)
                if prev != conn.name:
                    diags.append(
                        Diagnostic(
                            severity="error",
                            file=spec_file,
                            message=(
                                f"Interface '{block_id}.{if_name}' is used by multiple "
                                f"connections ('{prev}' and '{conn.name}'). Fan-out is not "
                                "supported; each interface may appear in exactly one "
                                "connection (use an interconnect block for multiple targets)."
                            ),
                        )
                    )
            if conn.protocol not in protocols:
                diags.append(
                    Diagnostic(
                        severity="error",
                        file=spec_file,
                        message=(
                            f"Connection '{conn.name}' uses unknown protocol "
                            f"'{conn.protocol}'. Valid: {list(protocols)}."
                        ),
                    )
                )

            endpoints = [
                (conn.from_block, conn.from_if),
                (conn.to_block, conn.to_if),
            ]
            for block_id, if_name in endpoints:
                if (block_id, if_name) not in iface_map:
                    diags.append(
                        Diagnostic(
                            severity="error",
                            file=spec_file,
                            message=(
                                f"Connection '{conn.name}' references missing "
                                f"interface '{block_id}.{if_name}'."
                            ),
                        )
                    )
                else:
                    connected.add((block_id, if_name))
                    if iface_map[(block_id, if_name)] != conn.protocol:
                        diags.append(
                            Diagnostic(
                                severity="error",
                                file=spec_file,
                                message=(
                                    f"Protocol mismatch on '{conn.name}': connection is "
                                    f"'{conn.protocol}' but '{block_id}.{if_name}' is "
                                    f"'{iface_map[(block_id, if_name)]}'."
                                ),
                            )
                        )

        # 3. Warn on any declared interface not wired in spec.connections
        for block_id, if_name in iface_map:
            if (block_id, if_name) not in connected:
                diags.append(
                    Diagnostic(
                        severity="warning",
                        file=spec_file,
                        message=(
                            f"Interface '{block_id}.{if_name}' is not referenced "
                            "in 'connections' and will be left unconnected."
                        ),
                    )
                )

        return diags

    def _parse_addr_range(self, block: SoCBlock) -> tuple[int, int] | str:
        if not block.base_addr or not block.size:
            return f"Slave '{block.id}' is missing base_addr or size."
        try:
            base = int(block.base_addr.replace("_", ""), 0)
        except ValueError:
            return f"Slave '{block.id}' has invalid base_addr '{block.base_addr}'."

        match = SIZE_RE.match(block.size.strip())
        if not match:
            return f"Slave '{block.id}' has invalid size '{block.size}'."
        amount, unit = int(match.group(1)), (match.group(2) or "B").upper()
        size_bytes = amount * SIZE_MULT[unit]
        if size_bytes <= 0:
            return f"Slave '{block.id}' has non-positive size '{block.size}'; size must be > 0."
        return base, base + size_bytes

    def _render_sv(
        self,
        spec: SoCSpec,
        protocols: dict[str, ProtocolSpec],
        top_module: str = "soc_top",
    ) -> str:
        clk_ports = [f"    input  logic {c.name}," for c in spec.clocks]
        lines = [
            "// Auto-generated by SocGeneratorAdapter from spec/soc_spec.json",
            f"// SoC: {spec.name}",
            "/* verilator lint_off UNUSED */",
            f"module {top_module} (",
            *clk_ports,
            "    input  logic rst_n,",
            "    output logic status_ok",
            ");",
            "",
            *self._render_wires(spec, protocols),
            *self._render_instances(spec, protocols),
            "    assign status_ok = rst_n;",
            "",
            "endmodule",
            "/* verilator lint_on UNUSED */",
            "",
        ]
        return "\n".join(lines)

    def _render_wires(
        self, spec: SoCSpec, protocols: dict[str, ProtocolSpec]
    ) -> list[str]:
        if not spec.connections:
            return []
        lines = ["    // --- Interconnect Bus Wires ---"]
        crossings = self._clock_crossings(spec)
        for conn in spec.connections:
            proto = protocols.get(conn.protocol)
            if not proto:
                continue
            lines.append(
                f"    // {conn.name}: {conn.from_block}.{conn.from_if} -> "
                f"{conn.to_block}.{conn.to_if} ({conn.protocol})"
            )
            if conn.name in crossings:
                lines.append(f"    // WARNING: clock domain crossing without a bridge: {crossings[conn.name]}")
            for sig in proto.signals:
                rng = f"[{sig.width - 1}:0] " if sig.width > 1 else ""
                lines.append(f"    logic {rng}{conn.name}_{sig.name};")
            lines.append("")
        return lines

    def _render_instances(
        self, spec: SoCSpec, protocols: dict[str, ProtocolSpec]
    ) -> list[str]:
        lines = ["    // --- Module Instantiations ---"]
        conn_map: dict[tuple[str, str], str] = {}
        for conn in spec.connections:
            conn_map[(conn.from_block, conn.from_if)] = conn.name
            conn_map[(conn.to_block, conn.to_if)] = conn.name

        for block in spec.blocks:
            if not block.module:
                lines.append(f"    // [SKIP] {block.id}: no 'module' defined")
                continue

            port_lines = [
                f"        .{block.clock_port}({block.clock})",
                f"        .{block.reset_port}(rst_n)",
            ]
            for iface in block.interfaces:
                wire_prefix = conn_map.get((block.id, iface.name))
                proto = protocols.get(iface.protocol)
                if not wire_prefix or not proto:
                    continue
                for sig in proto.signals:
                    port_lines.append(
                        f"        .{iface.prefix}{sig.name}({wire_prefix}_{sig.name})"
                    )

            if block.parameters:
                params = ", ".join(f".{k}({v})" for k, v in block.parameters.items())
                lines.append(f"    {block.module} #({params}) u_{block.id} (")
            else:
                lines.append(f"    {block.module} u_{block.id} (")

            lines.append(",\n".join(port_lines))
            lines.append("    );")
            lines.append("")
        return lines

    def _failed_result(self, run_id: str, msg: str) -> ToolRunResult:
        return ToolRunResult(
            run_id=run_id,
            tool_id=self.tool_id,
            capability=self.capability,
            status="failed",
            summary=msg,
            diagnostics=[Diagnostic(severity="error", message=msg)],
        )
