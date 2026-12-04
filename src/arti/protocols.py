"""Protocol-specific embedded model renderers.

Each function returns a C++ wrapper string that drives the correct bus
handshake on a Verilated RTL model, exposing a uniform C API:

    void arti_rtl_model_init(void);
    int  arti_rtl_model_write(uint64_t addr, uint64_t data, unsigned size);
    int  arti_rtl_model_read(uint64_t addr, uint64_t *data, unsigned size);
    int  arti_rtl_model_check_irq(unsigned index);   // only if interrupts exist
"""


def _common_header(irq_count):
    irq_decl = ""
    if irq_count > 0:
        irq_decl = "int arti_rtl_model_check_irq(unsigned index);\n"
    return (
        "#ifndef ARTI_RTL_MODEL_H\n"
        "#define ARTI_RTL_MODEL_H\n"
        "#include <stdint.h>\n"
        "#ifdef __cplusplus\n"
        'extern "C" {\n'
        "#endif\n"
        "void arti_rtl_model_init(void);\n"
        "int arti_rtl_model_write(uint64_t addr, uint64_t data, unsigned size);\n"
        "int arti_rtl_model_read(uint64_t addr, uint64_t *data, unsigned size);\n"
        "typedef int (*arti_mem_read_cb)(uint64_t addr, uint8_t *data, unsigned size, uint64_t transaction_id);\n"
        "typedef int (*arti_mem_write_cb)(uint64_t addr, const uint8_t *data, unsigned size, uint64_t byte_mask, uint64_t transaction_id);\n"
        "void arti_rtl_model_set_memory_callbacks(arti_mem_read_cb read_cb, arti_mem_write_cb write_cb);\n"
        + irq_decl +
        "#ifdef __cplusplus\n"
        "}\n"
        "#endif\n"
        "#endif\n"
    )


def _irq_check_func(interrupts, axi_write_guard=False):
    if not interrupts:
        return ""
    lines = []
    lines.append("")
    lines.append('extern "C" int arti_rtl_model_check_irq(unsigned index)')
    lines.append("{")
    lines.append("    if (!g_rtl)")
    lines.append("        return 0;")
    if axi_write_guard:
        lines.append("    if (g_arti_axi_write_failed) return 0;")
    lines.append("    switch (index) {")
    for idx, irq in enumerate(interrupts):
        lines.append("        case {}: tick(); return g_rtl->{} ? 1 : 0;".format(idx, irq["name"]))
    lines.append("        default: return 0;")
    lines.append("    }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def _axi_master_memory_parts(prefix, signal, data_width, ports):
    """Byte arrays preserve every Verilator wide word and callback strobe.

    Keep memory data independent of the scalar MMIO C ABI. AXI4 has no WID;
    accepted W beats queue independently and are consumed by one active AW.
    """
    ident = "".join(c if c.isalnum() or c == "_" else "_"
                    for c in prefix.removeprefix("io_").rstrip("_"))
    n = data_width // 8
    q = "g_" + ident
    has_ids = prefix + "awid" in ports
    awid, arid = (f"g_rtl->{prefix}{name}" if has_ids else "0"
                  for name in ("awid", "arid"))
    awburst, arburst = (f"g_rtl->{prefix}{name}" if prefix + name in ports else "1"
                        for name in ("awburst", "arburst"))
    glob = [
        f"struct ArtiAxiWriteBeat_{ident} {{ uint8_t data[{n}]; uint64_t strb; bool last; }};",
        f"struct ArtiAxiWriteResp_{ident} {{ uint64_t id; uint8_t resp; }};",
        f"struct ArtiAxiReadBeat_{ident} {{ uint8_t data[{n}]; uint64_t id; uint8_t resp; bool last; }};",
        f"static std::deque<ArtiAxiWriteBeat_{ident}> {q}_wbeats;",
        f"static std::deque<ArtiAxiWriteResp_{ident}> {q}_bresp;",
        f"static std::deque<ArtiAxiReadBeat_{ident}> {q}_rresp;",
        f"static bool {q}_aw_active;",
        f"static uint64_t {q}_aw_addr, {q}_aw_id;",
        f"static unsigned {q}_aw_size, {q}_aw_beat, {q}_aw_beats, {q}_aw_burst;",
        f"static int {q}_write_status;",
    ]
    drive = [
        f"    g_rtl->{signal['awready']} = !{q}_aw_active && {q}_bresp.size() < 16;",
        f"    g_rtl->{signal['wready']} = {q}_wbeats.size() < 256;",
        f"    g_rtl->{signal['arready']} = {q}_rresp.size() < 256;",
        f"    g_rtl->{signal['bvalid']} = !{q}_bresp.empty();",
        f"    g_rtl->{signal['bresp']} = {q}_bresp.empty() ? 0 : {q}_bresp.front().resp;",
        f"    g_rtl->{signal['rvalid']} = !{q}_rresp.empty();",
        f"    g_rtl->{signal['rresp']} = {q}_rresp.empty() ? 0 : {q}_rresp.front().resp;",
        f"    g_rtl->{signal['rlast']} = !{q}_rresp.empty() && {q}_rresp.front().last;",
    ]
    if has_ids:
        drive.extend([
            f"    g_rtl->{prefix}bid = {q}_bresp.empty() ? 0 : {q}_bresp.front().id;",
            f"    g_rtl->{prefix}rid = {q}_rresp.empty() ? 0 : {q}_rresp.front().id;",
        ])
    # Verilator uses a scalar through64 bits and indexed32-bit words above it.
    if data_width <= 64:
        drive.extend([
            "    { uint64_t data = 0;",
            f"      if (!{q}_rresp.empty()) for (unsigned i=0; i<{n}; ++i)",
            f"          data |= (uint64_t){q}_rresp.front().data[i] << (8*i);",
            f"      g_rtl->{signal['rdata']} = data; }}",
        ])
        byte = f"(uint8_t)((uint64_t)g_rtl->{signal['wdata']} >> (8*i))"
    else:
        drive.extend([
            f"    for (unsigned w=0; w<{n // 4}; ++w) {{",
            "        uint32_t data = 0;",
            f"        if (!{q}_rresp.empty()) for (unsigned b=0; b<4; ++b)",
            f"            data |= (uint32_t){q}_rresp.front().data[4*w+b] << (8*b);",
            f"        g_rtl->{signal['rdata']}[w] = data;",
            "    }",
        ])
        byte = f"(uint8_t)(g_rtl->{signal['wdata']}[i/4] >> (8*(i%4)))"
    capture = f"""
    if (!{q}_bresp.empty() && g_rtl->{signal['bready']}) {q}_bresp.pop_front();
    if (!{q}_rresp.empty() && g_rtl->{signal['rready']}) {q}_rresp.pop_front();
    if (g_rtl->{signal['awvalid']} && g_rtl->{signal['awready']}) {{
        {q}_aw_active = true;
        {q}_aw_addr = g_rtl->{signal['awaddr']}; {q}_aw_id = {awid};
        unsigned log_size = g_rtl->{signal['awsize']};
        {q}_aw_size = log_size <= 6 ? 1u << log_size : 0;
        {q}_aw_beat = 0; {q}_aw_beats = 1u + g_rtl->{signal['awlen']};
        {q}_aw_burst = {awburst};
        {q}_write_status = !{q}_aw_size || {q}_aw_size > {n} || {q}_aw_burst > 1 ? -1 : 0;
    }}
    if (g_rtl->{signal['wvalid']} && g_rtl->{signal['wready']}) {{
        ArtiAxiWriteBeat_{ident} w = {{}};
        for (unsigned i=0; i<{n}; ++i) w.data[i] = {byte};
        w.strb = g_rtl->{signal['wstrb']}; w.last = g_rtl->{signal['wlast']};
        {q}_wbeats.push_back(w);
    }}
    if ({q}_aw_active && !{q}_wbeats.empty()) {{
        auto w = {q}_wbeats.front(); {q}_wbeats.pop_front();
        bool last = {q}_aw_beat + 1 == {q}_aw_beats;
        if (w.last != last) {q}_write_status = -1;
        if ({q}_aw_size && {q}_aw_size <= {n} && {q}_aw_burst <= 1) {{
            uint64_t addr = {q}_aw_addr;
            if ({q}_aw_burst && {q}_aw_beat)
                addr = (addr & ~((uint64_t){q}_aw_size-1)) + (uint64_t){q}_aw_beat * {q}_aw_size;
            unsigned lane = addr & {n-1};
            unsigned size = {q}_aw_size - (addr & ({q}_aw_size-1));
            uint64_t mask = w.strb >> lane;
            if (size < 64) mask &= (UINT64_C(1) << size)-1;
            int status = mask ? (g_mem_write_cb ? g_mem_write_cb(addr, w.data+lane, size, mask, {q}_aw_id) : -1) : 0;
            if (status) {q}_write_status = status;
            if (g_arti_debug == 1 && mask) fprintf(stderr, "[artidbg] AXI-W {ident} addr=0x%llx size=%u mask=0x%llx id=%llu\\n", (unsigned long long)addr, size, (unsigned long long)mask, (unsigned long long){q}_aw_id);
        }}
        {q}_aw_beat++; g_arti_idle = 0;
        if (last) {{
            {q}_bresp.push_back({{{q}_aw_id, (uint8_t)({q}_write_status ? 2 : 0)}});
            {q}_aw_active = false;
        }}
    }}
    if (g_rtl->{signal['arvalid']} && g_rtl->{signal['arready']}) {{
        uint64_t base = g_rtl->{signal['araddr']}, id = {arid};
        unsigned log_size = g_rtl->{signal['arsize']};
        unsigned size = log_size <= 6 ? 1u << log_size : 0;
        unsigned beats = 1u + g_rtl->{signal['arlen']}, burst = {arburst};
        for (unsigned beat=0; beat<beats; ++beat) {{
            ArtiAxiReadBeat_{ident} r = {{}}; r.id=id; r.last=beat+1==beats;
            int status = -1;
            if (size && size <= {n} && burst <= 1) {{
                uint64_t addr = burst && beat ? (base & ~((uint64_t)size-1)) + (uint64_t)beat*size : base;
                unsigned lane=addr & {n-1}, transfer=size-(addr & (size-1));
                status = g_mem_read_cb ? g_mem_read_cb(addr, r.data+lane, transfer, id) : -1;
                if (status) memset(r.data, 0, sizeof(r.data));
                if (g_arti_debug == 1) fprintf(stderr, "[artidbg] AXI-R {ident} addr=0x%llx size=%u id=%llu\\n", (unsigned long long)addr, transfer, (unsigned long long)id);
            }}
            r.resp = status ? 2 : 0; {q}_rresp.push_back(r);
        }}
        g_arti_idle = 0;
    }}
""".strip("\n").splitlines()
    return glob, drive, capture


def _memory_bridge_for_axi4(signature):
    """Render memory responders for AXI masters and legacy private clients."""
    names = {p.name for p in signature.ports}
    ports = {p.name: p for p in signature.ports}

    # Discover AXI memory masters by protocol shape and signal direction. The
    # prefix is intentionally unconstrained: m_axi, memory_axi, and generated
    # Chisel names all work without exposing a GPU-specific naming ABI.
    master_required = {
        "awaddr": "output", "awlen": "output", "awsize": "output",
        "awvalid": "output", "awready": "input", "wdata": "output",
        "wstrb": "output", "wlast": "output", "wvalid": "output",
        "wready": "input", "bresp": "input", "bvalid": "input",
        "bready": "output", "araddr": "output", "arlen": "output",
        "arsize": "output", "arvalid": "output", "arready": "input",
        "rdata": "input", "rresp": "input", "rlast": "input",
        "rvalid": "input", "rready": "output",
    }
    axi_masters = []
    for name, port in ports.items():
        if not name.lower().endswith("awaddr") or port.direction != "output":
            continue
        prefix = name[:-len("awaddr")]
        signals = {suffix: prefix + suffix for suffix in master_required}
        if all(signal in ports and ports[signal].direction == direction
               for suffix, direction in master_required.items()
               for signal in (signals[suffix],)):
            data_width = ports[signals["wdata"]].width
            if data_width not in (8, 16, 32, 64, 128, 256, 512):
                raise ValueError("AXI memory master data width must be 8..512 power-of-two bits")
            if (ports[signals["rdata"]].width != data_width or
                    ports[signals["wstrb"]].width != data_width // 8):
                raise ValueError("AXI memory master data/strobe widths do not match")
            ids = [prefix + suffix in ports for suffix in ("awid", "bid", "arid", "rid")]
            if any(ids) and not all(ids):
                raise ValueError("AXI memory master IDs must be present on all four channels")
            if all(ids) and any(
                    not 1 <= ports[prefix + suffix].width <= 64 or
                    ports[prefix + suffix].direction != direction
                    for suffix, direction in (("awid", "output"), ("bid", "input"),
                                              ("arid", "output"), ("rid", "input"))):
                raise ValueError("AXI memory master IDs require expected directions and 1..64-bit widths")
            if all(ids) and any(ports[prefix + a].width != ports[prefix + b].width
                                for a, b in (("awid", "bid"), ("arid", "rid"))):
                raise ValueError("AXI memory master request/response ID widths do not match")
            if any(not 1 <= ports[signals[s]].width <= 64 for s in ("awaddr", "araddr")):
                raise ValueError("AXI memory master addresses must fit the 64-bit callback ABI")
            axi_masters.append((prefix, signals, data_width))
    word_channels = []
    for prefix in ("io_cbMem", "io_fbMem", "io_texMem"):
        required = {
            f"{prefix}_req_ready", f"{prefix}_req_valid",
            f"{prefix}_req_bits_write", f"{prefix}_req_bits_addr",
            f"{prefix}_req_bits_data", f"{prefix}_resp_ready",
            f"{prefix}_resp_valid", f"{prefix}_resp_bits_data",
            f"{prefix}_resp_bits_write",
        }
        if required <= names:
            # Address-tagged responses: parallel masters (e.g. the output
            # merger) match completions by request address.
            word_channels.append((prefix, f"{prefix}_resp_bits_addr" in names))

    line_channels = []
    for stem in ("io_kernelMem", "io_kernelWordMem"):
        req = stem + "Req"
        resp = stem + "Resp"
        required = {
            f"{req}_ready", f"{req}_valid", f"{req}_bits_address",
            f"{req}_bits_writeData", f"{req}_bits_byteMask",
            f"{req}_bits_isWrite", f"{req}_bits_sizeLog2",
            f"{req}_bits_transactionId", f"{resp}_ready",
            f"{resp}_valid", f"{resp}_bits_readData",
            f"{resp}_bits_fault", f"{resp}_bits_transactionId",
        }
        if required <= names:
            line_channels.append((req, resp))

    if not word_channels and not line_channels and not axi_masters:
        return "", "", ""

    globals_ = [
        "struct ArtiWordResp { uint64_t addr; uint32_t data; bool write; };",
        "struct ArtiLineResp { uint32_t data[16]; uint8_t fault; uint64_t id; };",
        "static unsigned g_arti_idle;",
        "static int g_arti_debug = -1;",
        "static unsigned long long g_arti_memdbg;",
    ]
    drive = []
    capture = []
    for prefix, signal, data_width in axi_masters:
        parts = _axi_master_memory_parts(prefix, signal, data_width, ports)
        globals_.extend(parts[0])
        drive.extend(parts[1])
        capture.extend(parts[2])
    for prefix, word_tagged in word_channels:
        ident = prefix.removeprefix("io_")
        globals_.append(f"static std::deque<ArtiWordResp> g_{ident}_resp;")
        # Requests are always accepted and responses queue in order: this
        # mirrors a one-cycle-latency memory and never back-pressures the
        # request channel, which some pipelined masters rely on.
        drive = drive + [
            f"    g_rtl->{prefix}_req_ready = 1;",
            f"    g_rtl->{prefix}_resp_valid = !g_{ident}_resp.empty();",
            f"    if (!g_{ident}_resp.empty()) {{",
            f"        g_rtl->{prefix}_resp_bits_data = g_{ident}_resp.front().data;",
            f"        g_rtl->{prefix}_resp_bits_write = g_{ident}_resp.front().write;",
        ]
        if word_tagged:
            drive.append(f"        g_rtl->{prefix}_resp_bits_addr = g_{ident}_resp.front().addr;")
        drive = drive + [
            "    }",
        ]
        capture.extend([
            f"    if (!g_{ident}_resp.empty() && g_rtl->{prefix}_resp_ready)",
            f"        g_{ident}_resp.pop_front();",
            f"    if (g_rtl->{prefix}_req_valid && g_rtl->{prefix}_req_ready) {{",
            "        uint8_t bytes[4] = {0, 0, 0, 0};",
            f"        uint64_t addr = g_rtl->{prefix}_req_bits_addr;",
            f"        bool write = g_rtl->{prefix}_req_bits_write;",
            f"        uint32_t word = g_rtl->{prefix}_req_bits_data;",
            "        int status = -1;",
            "        if (write && g_mem_write_cb) {",
            "            memcpy(bytes, &word, sizeof(word));",
            "            status = g_mem_write_cb(addr, bytes, 4, 0xf, 0);",
            "        } else if (!write && g_mem_read_cb) {",
            "            status = g_mem_read_cb(addr, bytes, 4, 0);",
            "            memcpy(&word, bytes, sizeof(word));",
            "        }",
            f"        g_arti_idle = 0;",
            f'        if (g_arti_debug == 1) fprintf(stderr, "[artidbg] {ident} req#%llu %s addr=0x%llx\\n", g_arti_memdbg, write ? "W" : "R", (unsigned long long)addr);',
            f"        g_arti_memdbg++;",
            f"        g_{ident}_resp.push_back({{addr, word, write}});",
            "    }",
        ])

    for req, resp in line_channels:
        ident = req.removeprefix("io_")
        globals_.append(f"static std::deque<ArtiLineResp> g_{ident}_resp;")
        drive.extend([
            f"    g_rtl->{req}_ready = 1;",
            f"    g_rtl->{resp}_valid = !g_{ident}_resp.empty();",
            f"    if (!g_{ident}_resp.empty()) {{",
            f"        for (unsigned i = 0; i < 16; i++) g_rtl->{resp}_bits_readData[i] = g_{ident}_resp.front().data[i];",
            f"        g_rtl->{resp}_bits_fault = g_{ident}_resp.front().fault;",
            f"        g_rtl->{resp}_bits_transactionId = g_{ident}_resp.front().id;",
            "    }",
        ])
        capture.extend([
            f"    if (!g_{ident}_resp.empty() && g_rtl->{resp}_ready)",
            f"        g_{ident}_resp.pop_front();",
            f"    if (g_rtl->{req}_valid && g_rtl->{req}_ready) {{",
            "        uint8_t bytes[64] = {0};",
            f"        uint64_t addr = g_rtl->{req}_bits_address;",
            f"        unsigned size = 1u << g_rtl->{req}_bits_sizeLog2;",
            "        if (size > 64) size = 64;",
            f"        uint64_t id = g_rtl->{req}_bits_transactionId;",
            f"        bool write = g_rtl->{req}_bits_isWrite;",
            "        int status = -1;",
            "        if (write && g_mem_write_cb) {",
            f"            memcpy(bytes, &g_rtl->{req}_bits_writeData, sizeof(bytes));",
            f"            status = g_mem_write_cb(addr, bytes, size, g_rtl->{req}_bits_byteMask, id);",
            "        } else if (!write && g_mem_read_cb) {",
            "            status = g_mem_read_cb(addr, bytes, size, id);",
            "        }",
            f"        ArtiLineResp r;",
            f"        memcpy(r.data, bytes, sizeof(bytes));",
            f"        r.fault = status != 0;",
            f"        r.id = id;",
            f"        g_arti_idle = 0;",
            f"        g_{ident}_resp.push_back(r);",
            "    }",
        ])
    return "\n".join(globals_), "\n".join(drive), "\n".join(capture)


def _preamble(mod, clk, rst, memory_globals="", memory_drive="", memory_capture="", irq_name="", axi_control=None):
    lines = []
    lines.append("// Auto-generated by arti \u2014 do not edit.")
    lines.append('#include "V{}.h"'.format(mod))
    lines.append('#include "verilated.h"')
    lines.append('#include "arti_rtl_model.h"')
    lines.append("#include <memory>")
    lines.append("#include <cstdio>")
    lines.append("#include <deque>")
    lines.append("#include <cstring>")
    lines.append("#include <cstdlib>")
    lines.append("")
    lines.append("static VerilatedContext *g_ctx = nullptr;")
    lines.append("static V{} *g_rtl = nullptr;".format(mod))
    lines.append("static arti_mem_read_cb g_mem_read_cb = nullptr;")
    lines.append("static arti_mem_write_cb g_mem_write_cb = nullptr;")
    if memory_globals:
        lines.append(memory_globals)
    else:
        # tick/settle also exist for register-only devices without a memory
        # master. Do not depend on memory-bridge generation for these globals.
        lines.append("static unsigned g_arti_idle;")
        lines.append("static int g_arti_debug = -1;")
    if axi_control:
        lines.append("// A timed-out split transfer cannot be safely canceled or reused.")
        lines.append("static bool g_arti_axi_write_failed;")
        lines.append("static bool g_arti_axi_aw_fire, g_arti_axi_w_fire, g_arti_axi_b_fire;")
        lines.append("static unsigned g_arti_axi_b_response;")
    lines.append("")
    lines.append("extern \"C\" void arti_rtl_model_set_memory_callbacks(arti_mem_read_cb read_cb, arti_mem_write_cb write_cb)")
    lines.append("{")
    lines.append("    g_mem_read_cb = read_cb;")
    lines.append("    g_mem_write_cb = write_cb;")
    lines.append("}")
    lines.append("static void tick(void)")
    lines.append("{")
    if axi_control:
        lines.append("    if (g_arti_axi_write_failed) return;")
    if memory_drive:
        lines.append(memory_drive)
    lines.append("    g_rtl->{} = 0;".format(clk))
    lines.append("    g_rtl->eval();")
    if axi_control:
        # Memory drive and low-clock evaluation can change combinational
        # READY. Sample the actual offered edge here, never after posedge.
        for channel in ('AW', 'W', 'B'):
            lines.append("    g_arti_axi_{}_fire = g_rtl->{} && g_rtl->{};".format(
                channel.lower(), axi_control[channel+'VALID'], axi_control[channel+'READY']))
        lines.append("    g_arti_axi_b_response = g_rtl->{};".format(axi_control['BRESP']))
    if memory_capture:
        lines.append(memory_capture)
    lines.append("    g_rtl->{} = 1;".format(clk))
    lines.append("    g_rtl->eval();")
    lines.append("    g_arti_idle++;")
    lines.append("}")
    lines.append("")
    lines.append("// Advance the model after each host-driven MMIO transaction. Real RTL")
    lines.append("// runs continuously at its configured clock while the guest CPU only")
    lines.append("// pokes registers, so a QEMU model otherwise starves between MMIO")
    lines.append("// bursts (CFRunLoop-based hosts never service main-loop timers while")
    lines.append("// the guest runs).")
    lines.append("#ifndef ARTI_MODEL_MMIO_ADVANCE_CYCLES")
    lines.append("#define ARTI_MODEL_MMIO_ADVANCE_CYCLES 500000")
    lines.append("#ifndef ARTI_MODEL_IDLE_GRACE")
    lines.append("#define ARTI_MODEL_IDLE_GRACE 20000")
    lines.append("#endif")
    lines.append("#endif")
    lines.append("static void arti_model_settle(void)")
    lines.append("{")
    lines.append("    if (g_arti_debug < 0)")
    lines.append("        g_arti_debug = getenv(\"ARTI_MODEL_DEBUG\") ? 1 : 0;")
    lines.append("    g_arti_idle = 0;")
    lines.append("    for (unsigned i = 0; i < ARTI_MODEL_MMIO_ADVANCE_CYCLES; i++) {")
    lines.append("        tick();")
    if irq_name:
        lines.append("        if (g_rtl->{})".format(irq_name))
        lines.append("            break;")
    lines.append("        if (g_arti_idle > ARTI_MODEL_IDLE_GRACE)")
    lines.append("            break;")
    lines.append("    }")
    lines.append("    if (g_arti_debug)")
    lines.append("        fprintf(stderr, \"[artidbg] settle end: irq=%u idle=%u\\n\",")
    lines.append("                (unsigned)%s, g_arti_idle);" % ("g_rtl->"+irq_name if irq_name else "0"))
    lines.append("}")
    return "\n".join(lines)


def _axi_write_handshake(mapping, timeout):
    """Actual pre-edge fires captured by tick; no speculative READY sampling.

    A timeout preserves original pending offers and freezes the failed model.
    There is no cancel/reset ABI with which to recover a half-issued write.
    A fully consumed error B is instead a drained, reusable transaction.
    """
    return [
        "    bool aw_done = false, w_done = false;",
        f"    for (unsigned i = 0; i < {timeout}; i++) {{",
        "        tick();",
        "        aw_done |= g_arti_axi_aw_fire; w_done |= g_arti_axi_w_fire;",
        f"        if (aw_done) g_rtl->{mapping['AWVALID']} = 0;",
        f"        if (w_done) g_rtl->{mapping['WVALID']} = 0;",
        "        if (aw_done && w_done) break;",
        "    }",
        "    if (!aw_done || !w_done) {",
        "        g_arti_axi_write_failed = true;",
        '        fprintf(stderr, "ARTI AXI write request timeout; model requires recreation\\n");',
        "        return -1;",
        "    }",
        f"    g_rtl->{mapping['BREADY']} = 1;",
        "    bool b_done = false; unsigned write_response = 0;",
        f"    for (unsigned i = 0; i < {timeout}; i++) {{",
        "        tick();",
        "        if (g_arti_axi_b_fire) {",
        "            b_done = true; write_response = g_arti_axi_b_response; break;",
        "        }",
        "    }",
        "    if (!b_done) {",
        "        g_arti_axi_write_failed = true;",
        '        fprintf(stderr, "ARTI AXI write response timeout; model requires recreation\\n");',
        "        return -1;",
        "    }",
        "    idle();",
        "    g_rtl->eval();",
        "    if (write_response)",
        '        fprintf(stderr, "ARTI AXI write failed BRESP=%u\\n", write_response);',
    ]


def _init_func(mod, clk, rst, idle_body):
    lines = []
    lines.append("")
    lines.append('extern "C" void arti_rtl_model_init(void)')
    lines.append("{")
    lines.append("    if (g_rtl)")
    lines.append("        return;")
    lines.append("    g_ctx = new VerilatedContext;")
    lines.append("    const char *argv[] = {nullptr};")
    lines.append("    g_ctx->commandArgs(0, argv);")
    lines.append('    g_rtl = new V{}{{g_ctx, "ARTI_RTL"}};'.format(mod))
    lines.append("    g_rtl->{} = 0;".format(clk))
    reset_asserted = 1 if rst == "reset" else 0
    reset_deasserted = 0 if rst == "reset" else 1
    lines.append("    g_rtl->{} = {};".format(rst, reset_asserted))
    lines.append(idle_body)
    lines.append("    g_rtl->eval();")
    lines.append("    tick();")
    lines.append("    g_rtl->{} = {};".format(rst, reset_deasserted))
    lines.append("    g_rtl->eval();")
    lines.append("    tick();")
    lines.append("}")
    return "\n".join(lines)


def render_axi_lite_model(config, signature, mapping, port_by_name, interrupts):
    mod = signature.module_name
    addr_width = port_by_name[mapping["AWADDR"]].width
    addr_mask = (1 << addr_width) - 1
    data_width = config.data_width
    data_type = "uint32_t" if data_width <= 32 else "uint64_t"
    max_bytes = data_width // 8
    max_bytes_m1 = max_bytes - 1
    has_wstrb = "WSTRB" in mapping
    timeout = config.timeout_cycles
    clk = mapping["ACLK"]
    rst = mapping["ARESETN"]
    awaddr = mapping["AWADDR"]
    awvalid = mapping["AWVALID"]
    awready = mapping["AWREADY"]
    wdata = mapping["WDATA"]
    wvalid = mapping["WVALID"]
    wready = mapping["WREADY"]
    bvalid = mapping["BVALID"]
    bready = mapping["BREADY"]
    araddr = mapping["ARADDR"]
    arvalid = mapping["ARVALID"]
    arready = mapping["ARREADY"]
    rdata = mapping["RDATA"]
    rvalid = mapping["RVALID"]
    rready = mapping["RREADY"]
    wstrb = mapping.get("WSTRB", "")

    idle_body = "\n".join([
        "    g_rtl->{} = 0;".format(awvalid),
        "    g_rtl->{} = 0;".format(wvalid),
        "    g_rtl->{} = 0;".format(bready),
        "    g_rtl->{} = 0;".format(arvalid),
        "    g_rtl->{} = 0;".format(rready),
    ])

    memory_globals, memory_drive, memory_capture = _memory_bridge_for_axi4(signature)
    lines = [_preamble(mod, clk, rst, memory_globals, memory_drive,
                       memory_capture, irq_name=interrupts[0]['name'] if interrupts else '',
                       axi_control=mapping)]
    lines.append("")
    lines.append(_init_func(mod, clk, rst, idle_body))
    lines.append("")
    lines.append("static void idle(void)")
    lines.append("{")
    lines.append(idle_body)
    lines.append("}")
    lines.append("")
    # write function
    lines.append('extern "C" int arti_rtl_model_write(uint64_t addr, uint64_t data, unsigned size)')
    lines.append("{")
    lines.append("    if (!g_rtl || g_arti_axi_write_failed || size == 0 || size > {})".format(max_bytes))
    lines.append("        return -1;")
    lines.append("    uint32_t addr_val = (uint32_t)(addr & {:#04x});".format(addr_mask))
    lines.append("    unsigned lane_shift = addr_val & ({});".format(max_bytes_m1))
    lines.append("    {} word = ({})(({})data << (lane_shift * 8));".format(
        data_type, data_type, data_type))
    lines.append("    uint8_t wstrb = (uint8_t)((1u << size) - 1u) << lane_shift;")
    lines.append("    idle();")
    lines.append("    g_rtl->{} = addr_val;".format(awaddr))
    lines.append("    g_rtl->{} = word;".format(wdata))
    if has_wstrb:
        lines.append("    g_rtl->{} = wstrb;".format(wstrb))
    else:
        lines.append("    (void)wstrb;")
    lines.append("    g_rtl->{} = 1;".format(awvalid))
    lines.append("    g_rtl->{} = 1;".format(wvalid))
    lines.extend(_axi_write_handshake(mapping, timeout))
    lines.append("    arti_model_settle();")
    lines.append("    return write_response ? -1 : 0;")
    lines.append("}")
    lines.append("")
    # read function
    lines.append('extern "C" int arti_rtl_model_read(uint64_t addr, uint64_t *data, unsigned size)')
    lines.append("{")
    lines.append("    if (!g_rtl || g_arti_axi_write_failed || size == 0 || size > {})".format(max_bytes))
    lines.append("        return -1;")
    lines.append("    uint32_t addr_val = (uint32_t)(addr & {:#04x});".format(addr_mask))
    lines.append("    idle();")
    lines.append("    g_rtl->{} = addr_val;".format(araddr))
    lines.append("    g_rtl->{} = 1;".format(arvalid))
    lines.append("    g_rtl->eval();")
    lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(timeout))
    lines.append("        if (g_rtl->{}) {{ tick(); break; }}".format(arready))
    lines.append("        tick();")
    lines.append("    }")
    lines.append("    idle();")
    lines.append("    g_rtl->{} = 1;".format(rready))
    lines.append("    g_rtl->eval();")
    lines.append("    {} rdata_val = 0;".format(data_type))
    lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(timeout))
    lines.append("        if (g_rtl->{}) {{ rdata_val = g_rtl->{}; break; }}".format(rvalid, rdata))
    lines.append("        tick();")
    lines.append("    }")
    lines.append("    tick();")
    lines.append("    idle();")
    lines.append("    g_rtl->eval();")
    lines.append("    *data = rdata_val;")
    lines.append("    arti_model_settle();")
    lines.append("    return 0;")
    lines.append("}")
    lines.append(_irq_check_func(interrupts, axi_write_guard=True))
    return "\n".join(lines)


def render_apb_model(config, signature, mapping, port_by_name, interrupts):
    mod = signature.module_name
    addr_width = port_by_name[mapping["PADDR"]].width
    addr_mask = (1 << addr_width) - 1
    data_width = config.data_width
    data_type = "uint32_t" if data_width <= 32 else "uint64_t"
    max_bytes = data_width // 8
    timeout = config.timeout_cycles
    clk = mapping["PCLK"]
    rst = mapping["PRESETN"]
    addr = mapping["PADDR"]
    wdata = mapping["PWDATA"]
    rdata = mapping["PRDATA"]
    write = mapping["PWRITE"]
    sel = mapping["PSEL"]
    enable = mapping["PENABLE"]
    ready = mapping.get("PREADY", "")
    has_ready = bool(ready)

    idle_body = "\n".join([
        "    g_rtl->{} = 0;".format(sel),
        "    g_rtl->{} = 0;".format(enable),
        "    g_rtl->{} = 0;".format(write),
    ])

    lines = [_preamble(mod, clk, rst)]
    lines.append("")
    lines.append(_init_func(mod, clk, rst, idle_body))
    lines.append("")
    lines.append("static void idle(void)")
    lines.append("{")
    lines.append(idle_body)
    lines.append("}")
    lines.append("")
    # write function
    lines.append('extern "C" int arti_rtl_model_write(uint64_t addr, uint64_t data, unsigned size)')
    lines.append("{")
    lines.append("    if (!g_rtl || size == 0 || size > {})".format(max_bytes))
    lines.append("        return -1;")
    lines.append("    {} word = ({})data;".format(data_type, data_type))
    lines.append("    uint32_t addr_val = (uint32_t)(addr & {:#04x});".format(addr_mask))
    lines.append("    idle();")
    lines.append("    g_rtl->{} = addr_val;".format(addr))
    lines.append("    g_rtl->{} = word;".format(wdata))
    lines.append("    g_rtl->{} = 1;".format(write))
    lines.append("    g_rtl->{} = 1;".format(sel))
    lines.append("    g_rtl->{} = 0;".format(enable))
    lines.append("    g_rtl->eval();")
    lines.append("    tick();")
    lines.append("    g_rtl->{} = 1;".format(enable))
    lines.append("    g_rtl->eval();")
    if has_ready:
        lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(timeout))
        lines.append("        if (g_rtl->{}) {{ tick(); break; }}".format(ready))
        lines.append("        tick();")
        lines.append("    }")
    else:
        lines.append("    tick();")
    lines.append("    idle();")
    lines.append("    g_rtl->eval();")
    lines.append("    arti_model_settle();")
    lines.append("    return 0;")
    lines.append("}")
    lines.append("")
    # read function
    lines.append('extern "C" int arti_rtl_model_read(uint64_t addr, uint64_t *data, unsigned size)')
    lines.append("{")
    lines.append("    if (!g_rtl || size == 0 || size > {})".format(max_bytes))
    lines.append("        return -1;")
    lines.append("    uint32_t addr_val = (uint32_t)(addr & {:#04x});".format(addr_mask))
    lines.append("    idle();")
    lines.append("    g_rtl->{} = addr_val;".format(addr))
    lines.append("    g_rtl->{} = 0;".format(write))
    lines.append("    g_rtl->{} = 1;".format(sel))
    lines.append("    g_rtl->{} = 0;".format(enable))
    lines.append("    g_rtl->eval();")
    lines.append("    tick();")
    lines.append("    g_rtl->{} = 1;".format(enable))
    lines.append("    g_rtl->eval();")
    lines.append("    {} rdata_val = 0;".format(data_type))
    if has_ready:
        lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(timeout))
        lines.append("        if (g_rtl->{}) {{ rdata_val = g_rtl->{}; tick(); break; }}".format(ready, rdata))
        lines.append("        tick();")
        lines.append("    }")
    else:
        lines.append("    rdata_val = g_rtl->{};".format(rdata))
        lines.append("    tick();")
    lines.append("    idle();")
    lines.append("    g_rtl->eval();")
    lines.append("    *data = rdata_val;")
    lines.append("    arti_model_settle();")
    lines.append("    return 0;")
    lines.append("}")
    lines.append(_irq_check_func(interrupts))
    return "\n".join(lines)


def render_axi4_model(config, signature, mapping, port_by_name, interrupts):
    mod = signature.module_name
    addr_width = port_by_name[mapping["AWADDR"]].width
    addr_mask = (1 << addr_width) - 1
    data_width = config.data_width
    data_type = "uint32_t" if data_width <= 32 else "uint64_t"
    max_bytes = data_width // 8
    max_bytes_m1 = max_bytes - 1
    has_wstrb = "WSTRB" in mapping
    timeout = config.timeout_cycles
    clk = mapping["ACLK"]
    rst = mapping["ARESETN"]
    awaddr = mapping["AWADDR"]
    awvalid = mapping["AWVALID"]
    awready = mapping["AWREADY"]
    wdata = mapping["WDATA"]
    wvalid = mapping["WVALID"]
    wready = mapping["WREADY"]
    bvalid = mapping["BVALID"]
    bready = mapping["BREADY"]
    araddr = mapping["ARADDR"]
    arvalid = mapping["ARVALID"]
    arready = mapping["ARREADY"]
    rdata = mapping["RDATA"]
    rvalid = mapping["RVALID"]
    rready = mapping["RREADY"]
    awlen = mapping["AWLEN"]
    awsize = mapping["AWSIZE"]
    awburst = mapping["AWBURST"]
    wlast = mapping["WLAST"]
    arlen = mapping["ARLEN"]
    arsize = mapping["ARSIZE"]
    arburst = mapping["ARBURST"]
    rlast = mapping["RLAST"]
    wstrb = mapping.get("WSTRB", "")

    # Keep unbridged client request channels quiescent but ready. This avoids
    # an accidental X/0 ready input stalling the RTL before a future guest-
    # memory callback bridge is installed.
    mapped_ports = set(mapping.values())
    client_defaults = []
    for port in signature.ports:
        if port.name in mapped_ports or port.direction != "input":
            continue
        canon = port.name.upper()
        if canon.endswith("_READY") or canon.endswith("READY"):
            client_defaults.append("    g_rtl->{} = 1;".format(port.name))
        elif any(token in canon for token in ("_VALID", "VALID", "_FAULT", "FAULT")):
            client_defaults.append("    g_rtl->{} = 0;".format(port.name))
    idle_body = "\n".join([
        "    g_rtl->{} = 0;".format(awvalid),
        "    g_rtl->{} = 0;".format(wvalid),
        "    g_rtl->{} = 0;".format(bready),
        "    g_rtl->{} = 0;".format(arvalid),
        "    g_rtl->{} = 0;".format(rready),
    ] + client_defaults)

    memory_globals, memory_drive, memory_capture = _memory_bridge_for_axi4(signature)
    irq_name = interrupts[0]["name"] if interrupts else ""
    lines = [_preamble(mod, clk, rst, memory_globals, memory_drive,
                       memory_capture, irq_name, axi_control=mapping)]
    lines.append("")
    lines.append(_init_func(mod, clk, rst, idle_body))
    lines.append("")
    lines.append("static void idle(void)")
    lines.append("{")
    lines.append(idle_body)
    lines.append("}")
    lines.append("")
    # write function
    lines.append('extern "C" int arti_rtl_model_write(uint64_t addr, uint64_t data, unsigned size)')
    lines.append("{")
    lines.append("    if (!g_rtl || g_arti_axi_write_failed || size == 0 || size > {})".format(max_bytes))
    lines.append("        return -1;")
    lines.append("    {} word = ({})data;".format(data_type, data_type))
    lines.append("    uint32_t addr_val = (uint32_t)(addr & {:#04x});".format(addr_mask))
    lines.append("    uint8_t wstrb = (uint8_t)((1u << size) - 1u) << (addr_val & ({}));".format(max_bytes_m1))
    lines.append("    idle();")
    lines.append("    g_rtl->{} = addr_val;".format(awaddr))
    lines.append("    g_rtl->{} = 0;".format(awlen))
    lines.append("    g_rtl->{} = 2;".format(awsize))
    lines.append("    g_rtl->{} = 1;".format(awburst))
    lines.append("    g_rtl->{} = word;".format(wdata))
    lines.append("    g_rtl->{} = 1;".format(wlast))
    if has_wstrb:
        lines.append("    g_rtl->{} = wstrb;".format(wstrb))
    else:
        lines.append("    (void)wstrb;")
    lines.append("    g_rtl->{} = 1;".format(awvalid))
    lines.append("    g_rtl->{} = 1;".format(wvalid))
    lines.extend(_axi_write_handshake(mapping, timeout))
    if config.display_enabled and config.display_source == "guest-memory":
        # KMS publishes SCANOUT_BASE after its render fence retires. The AXI
        # write already clocked the register, so a long generic settle only
        # adds unrelated GPU cycles to this display-only transaction.
        lines.append("    if (addr == 0x{:x}u) {{".format(config.display_address_register))
        lines.append("        for (unsigned i = 0; i < 16; i++) tick();")
        lines.append("    } else {")
        lines.append("        arti_model_settle();")
        lines.append("    }")
    else:
        lines.append("    arti_model_settle();")
    lines.append("    return write_response ? -1 : 0;")
    lines.append("}")
    lines.append("")
    # read function
    lines.append('extern "C" int arti_rtl_model_read(uint64_t addr, uint64_t *data, unsigned size)')
    lines.append("{")
    lines.append("    if (!g_rtl || g_arti_axi_write_failed || size == 0 || size > {})".format(max_bytes))
    lines.append("        return -1;")
    lines.append("    uint32_t addr_val = (uint32_t)(addr & {:#04x});".format(addr_mask))
    lines.append("    idle();")
    lines.append("    g_rtl->{} = addr_val;".format(araddr))
    lines.append("    g_rtl->{} = 0;".format(arlen))
    lines.append("    g_rtl->{} = 2;".format(arsize))
    lines.append("    g_rtl->{} = 1;".format(arburst))
    lines.append("    g_rtl->{} = 1;".format(arvalid))
    lines.append("    g_rtl->eval();")
    lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(timeout))
    lines.append("        if (g_rtl->{}) {{ tick(); break; }}".format(arready))
    lines.append("        tick();")
    lines.append("    }")
    lines.append("    idle();")
    lines.append("    g_rtl->{} = 1;".format(rready))
    lines.append("    g_rtl->eval();")
    lines.append("    {} rdata_val = 0;".format(data_type))
    lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(timeout))
    lines.append("        if (g_rtl->{}) {{ rdata_val = g_rtl->{}; break; }}".format(rvalid, rdata))
    lines.append("        tick();")
    lines.append("    }")
    lines.append("    tick();")
    lines.append("    idle();")
    lines.append("    g_rtl->eval();")
    lines.append("    *data = rdata_val;")
    lines.append("    arti_model_settle();")
    lines.append("    return 0;")
    lines.append("}")
    lines.append(_irq_check_func(interrupts, axi_write_guard=True))
    return "\n".join(lines)


def render_ahb_model(config, signature, mapping, port_by_name, interrupts):
    mod = signature.module_name
    addr_width = port_by_name[mapping["HADDR"]].width
    addr_mask = (1 << addr_width) - 1
    data_width = config.data_width
    data_type = "uint32_t" if data_width <= 32 else "uint64_t"
    max_bytes = data_width // 8
    timeout = config.timeout_cycles
    clk = mapping["HCLK"]
    rst = mapping["HRESETN"]
    addr = mapping["HADDR"]
    wdata = mapping["HWDATA"]
    rdata = mapping["HRDATA"]
    write = mapping["HWRITE"]
    trans = mapping["HTRANS"]
    ready = mapping["HREADY"]

    idle_body = "\n".join([
        "    g_rtl->{} = 0;".format(trans),
        "    g_rtl->{} = 0;".format(write),
    ])

    lines = [_preamble(mod, clk, rst)]
    lines.append("")
    lines.append(_init_func(mod, clk, rst, idle_body))
    lines.append("")
    lines.append("static void idle(void)")
    lines.append("{")
    lines.append(idle_body)
    lines.append("}")
    lines.append("")
    # write function
    lines.append('extern "C" int arti_rtl_model_write(uint64_t addr, uint64_t data, unsigned size)')
    lines.append("{")
    lines.append("    if (!g_rtl || size == 0 || size > {})".format(max_bytes))
    lines.append("        return -1;")
    lines.append("    {} word = ({})data;".format(data_type, data_type))
    lines.append("    uint32_t addr_val = (uint32_t)(addr & {:#04x});".format(addr_mask))
    lines.append("    idle();")
    lines.append("    g_rtl->{} = addr_val;".format(addr))
    lines.append("    g_rtl->{} = 1;".format(write))
    lines.append("    g_rtl->{} = 2;".format(trans))
    lines.append("    g_rtl->eval();")
    lines.append("    tick();")
    lines.append("    g_rtl->{} = word;".format(wdata))
    lines.append("    g_rtl->{} = 0;".format(trans))
    lines.append("    g_rtl->eval();")
    lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(timeout))
    lines.append("        if (g_rtl->{}) {{ tick(); break; }}".format(ready))
    lines.append("        tick();")
    lines.append("    }")
    lines.append("    idle();")
    lines.append("    g_rtl->eval();")
    lines.append("    arti_model_settle();")
    lines.append("    return 0;")
    lines.append("}")
    lines.append("")
    # read function
    lines.append('extern "C" int arti_rtl_model_read(uint64_t addr, uint64_t *data, unsigned size)')
    lines.append("{")
    lines.append("    if (!g_rtl || size == 0 || size > {})".format(max_bytes))
    lines.append("        return -1;")
    lines.append("    uint32_t addr_val = (uint32_t)(addr & {:#04x});".format(addr_mask))
    lines.append("    idle();")
    lines.append("    g_rtl->{} = addr_val;".format(addr))
    lines.append("    g_rtl->{} = 0;".format(write))
    lines.append("    g_rtl->{} = 2;".format(trans))
    lines.append("    g_rtl->eval();")
    lines.append("    tick();")
    lines.append("    g_rtl->{} = 0;".format(trans))
    lines.append("    g_rtl->eval();")
    lines.append("    {} rdata_val = 0;".format(data_type))
    lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(timeout))
    lines.append("        if (g_rtl->{}) {{ rdata_val = g_rtl->{}; tick(); break; }}".format(ready, rdata))
    lines.append("        tick();")
    lines.append("    }")
    lines.append("    idle();")
    lines.append("    g_rtl->eval();")
    lines.append("    *data = rdata_val;")
    lines.append("    arti_model_settle();")
    lines.append("    return 0;")
    lines.append("}")
    lines.append(_irq_check_func(interrupts))
    return "\n".join(lines)


def render_axi_stream_model(config, signature, mapping, port_by_name, interrupts):
    mod = signature.module_name
    data_width = port_by_name[mapping["TDATA"]].width
    data_type = "uint32_t" if data_width <= 32 else "uint64_t"
    max_bytes = data_width // 8
    timeout = config.timeout_cycles
    clk = mapping["ACLK"]
    rst = mapping["ARESETN"]
    tdata = mapping["TDATA"]
    tvalid = mapping["TVALID"]
    tready = mapping["TREADY"]

    idle_body = "\n".join([
        "    g_rtl->{} = 0;".format(tvalid),
        "    g_rtl->{} = 0;".format(tready),
    ])

    lines = [_preamble(mod, clk, rst)]
    lines.append("")
    lines.append(_init_func(mod, clk, rst, idle_body))
    lines.append("")
    lines.append("static void idle(void)")
    lines.append("{")
    lines.append(idle_body)
    lines.append("}")
    lines.append("")
    # write function (push TX data)
    lines.append('extern "C" int arti_rtl_model_write(uint64_t addr, uint64_t data, unsigned size)')
    lines.append("{")
    lines.append("    (void)addr;")
    lines.append("    if (!g_rtl || size == 0 || size > {})".format(max_bytes))
    lines.append("        return -1;")
    lines.append("    {} word = ({})data;".format(data_type, data_type))
    lines.append("    idle();")
    lines.append("    g_rtl->{} = word;".format(tdata))
    lines.append("    g_rtl->{} = 1;".format(tvalid))
    lines.append("    g_rtl->eval();")
    lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(timeout))
    lines.append("        if (g_rtl->{}) {{ tick(); break; }}".format(tready))
    lines.append("        tick();")
    lines.append("    }")
    lines.append("    idle();")
    lines.append("    g_rtl->eval();")
    lines.append("    arti_model_settle();")
    lines.append("    return 0;")
    lines.append("}")
    lines.append("")
    # read function (pull RX data)
    lines.append('extern "C" int arti_rtl_model_read(uint64_t addr, uint64_t *data, unsigned size)')
    lines.append("{")
    lines.append("    (void)addr;")
    lines.append("    if (!g_rtl || size == 0 || size > {})".format(max_bytes))
    lines.append("        return -1;")
    lines.append("    idle();")
    lines.append("    g_rtl->{} = 1;".format(tready))
    lines.append("    g_rtl->eval();")
    lines.append("    {} rdata_val = 0;".format(data_type))
    lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(timeout))
    lines.append("        if (g_rtl->{}) {{ rdata_val = g_rtl->{}; tick(); break; }}".format(tvalid, tdata))
    lines.append("        tick();")
    lines.append("    }")
    lines.append("    idle();")
    lines.append("    g_rtl->eval();")
    lines.append("    *data = rdata_val;")
    lines.append("    arti_model_settle();")
    lines.append("    return 0;")
    lines.append("}")
    lines.append(_irq_check_func(interrupts))
    return "\n".join(lines)


MODEL_RENDERERS = {
    "axi-lite": render_axi_lite_model,
    "axi4": render_axi4_model,
    "apb": render_apb_model,
    "ahb": render_ahb_model,
    "axi-stream": render_axi_stream_model,
}


def render_model(protocol, config, signature, mapping, port_by_name, interrupts):
    renderer = MODEL_RENDERERS.get(protocol)
    if not renderer:
        raise ValueError("unsupported protocol for embedded model: {}".format(protocol))
    source = renderer(config, signature, mapping, port_by_name, interrupts)
    source += """
// Verilator's non-SystemC runtime may reference this legacy weak symbol.
double sc_time_stamp() { return 0; }
"""
    return source


def render_header(irq_count):
    return _common_header(irq_count)


def render_qemu_stub(mmio_size, interrupts, config=None):
    has_irq = bool(interrupts)
    irq_count = len(interrupts)
    has_display = bool(config and config.display_enabled)
    has_guest_scanout = bool(has_display and config.display_source == "guest-memory")
    has_mmio_vram = bool(has_display and not has_guest_scanout)
    # The GPU owns the mode through its scanout registers. The profile width
    # and height are only the elaborated maximum the copy buffer can hold.
    gpu_mode = bool(
        has_guest_scanout
        and config.display_width_register is not None
        and config.display_height_register is not None
    )

    lines = []
    lines.append("/* arti-qemu-stub-v5 */")
    lines.append('#include "qemu/osdep.h"')
    lines.append('#include "hw/core/sysbus.h"')
    lines.append('#include "qapi/error.h"')
    lines.append('#include "qemu/module.h"')
    lines.append('#include "arti_rtl_model.h"')
    lines.append('#include "system/address-spaces.h"')
    if has_display:
        lines.append('#include "ui/console.h"')
        lines.append('#include "qemu/error-report.h"')
        lines.append("#include <stdio.h>")

    lines.append('#include "qemu/thread.h"')
    if has_irq or (has_guest_scanout and config.display_refresh_hz > 0):
        lines.append('#include "qemu/timer.h"')
    if has_irq:
        lines.append('#include "hw/core/irq.h"')

    lines.append("")
    lines.append("#define ARTI_MMIO_SIZE 0x{}u".format(format(mmio_size, "x")))
    lines.append("#define ARTI_IRQ_COUNT {}u".format(irq_count))
    lines.append('#define TYPE_ARTI_RTL "arti-rtl"')
    lines.append("OBJECT_DECLARE_SIMPLE_TYPE(ArtiRtlState, ARTI_RTL)")
    lines.append("struct ArtiRtlState {")
    lines.append("    SysBusDevice parent_obj;")
    lines.append("    MemoryRegion mmio;")
    if has_irq:
        lines.append("    qemu_irq irq[{}];".format(irq_count))
        lines.append("    QEMUTimer *irq_timer;")
        lines.append("    int64_t irq_poll_ns;")
        lines.append("    int irq_prev[{}];".format(irq_count))
    if has_display:
        lines.append("    QemuConsole *con;")
        lines.append("    bool invalidate;")
    if has_mmio_vram:
        lines.append("    uint8_t *vram;")
    if has_guest_scanout:
        lines.append("    uint64_t scanout_addr;")
        lines.append("    uint32_t scanout_stride;")
        lines.append("    uint32_t scanout_width;")
        lines.append("    uint32_t scanout_height;")
        lines.append("    uint32_t scanout_format;")
        lines.append("    bool scanout_enable;")
        lines.append("    uint32_t scanout_enable_count;")
        if config.display_refresh_hz > 0:
            lines.append("    QEMUTimer *refresh_timer;")
    lines.append("};")
    lines.append("")

    lines.append("/* The model is shared between the vCPU thread (MMIO handlers) and the")
    lines.append(" * main loop (the IRQ poll timer); Verilated state is not thread-safe. */")
    lines.append("static QemuMutex arti_model_lock;")
    lines.append("")

    lines.append("static int arti_guest_read(uint64_t addr, uint8_t *data,")
    lines.append("                           unsigned size, uint64_t transaction_id)")
    lines.append("{")
    lines.append("    (void)transaction_id;")
    lines.append("    if (!size || size > 64) return -1;")
    lines.append("    return address_space_read(&address_space_memory, addr,")
    lines.append("                              MEMTXATTRS_UNSPECIFIED, data, size) == MEMTX_OK ? 0 : -1;")
    lines.append("}")
    lines.append("")
    lines.append("static int arti_guest_write(uint64_t addr, const uint8_t *data,")
    lines.append("                            unsigned size, uint64_t byte_mask,")
    lines.append("                            uint64_t transaction_id)")
    lines.append("{")
    lines.append("    (void)transaction_id;")
    lines.append("    if (!size || size > 64) return -1;")
    lines.append("    unsigned i = 0;")
    lines.append("    while (i < size) {")
    lines.append("        while (i < size && !(byte_mask & (UINT64_C(1) << i))) i++;")
    lines.append("        if (i == size) break;")
    lines.append("        unsigned first = i;")
    lines.append("        while (i < size && (byte_mask & (UINT64_C(1) << i))) i++;")
    lines.append("        if (address_space_write(&address_space_memory, addr + first,")
    lines.append("                                MEMTXATTRS_UNSPECIFIED, data + first,")
    lines.append("                                i - first) != MEMTX_OK)")
    lines.append("            return -1;")
    lines.append("    }")
    lines.append("    return 0;")
    lines.append("}")
    lines.append("")

    if has_irq:
        poll_ns = 100000
        lines.append("static void arti_update_irqs(ArtiRtlState *s)")
        lines.append("{")
        lines.append("    for (unsigned i = 0; i < {}; i++) {{".format(irq_count))
        lines.append("        int level = arti_rtl_model_check_irq(i);")
        lines.append("        if (level != s->irq_prev[i]) {")
        lines.append("            s->irq_prev[i] = level;")
        lines.append("            qemu_set_irq(s->irq[i], level);")
        lines.append("        }")
        lines.append("    }")
        lines.append("}")
        lines.append("")
        lines.append('/* The optional tick counter is present on FlashSim. Backends without it')
        lines.append(' * keep the original timer policy. */')
        lines.append('__attribute__((weak))')
        lines.append('void arti_rtl_model_skip_stats(uint64_t *ticks, uint64_t *commits,')
        lines.append('                              uint64_t *holds, uint64_t *wrote);')
        lines.append('void arti_rtl_model_skip_stats(uint64_t *ticks, uint64_t *commits,')
        lines.append('                              uint64_t *holds, uint64_t *wrote)')
        lines.append('{')
        lines.append('    if (ticks) *ticks = UINT64_MAX;')
        lines.append('    if (commits) *commits = 0;')
        lines.append('    if (holds) *holds = 0;')
        lines.append('    if (wrote) *wrote = 0;')
        lines.append('}')
        lines.append('#define ARTI_IRQ_ACTIVE_NS 100000')
        lines.append('#define ARTI_IRQ_IDLE_NS 8000000')
        lines.append('')
        lines.append('static void arti_irq_wake(ArtiRtlState *s)')
        lines.append('{')
        lines.append('    if (s->irq_poll_ns != ARTI_IRQ_ACTIVE_NS) {')
        lines.append('        s->irq_poll_ns = ARTI_IRQ_ACTIVE_NS;')
        lines.append('        timer_mod(s->irq_timer, qemu_clock_get_ns(QEMU_CLOCK_HOST) + s->irq_poll_ns);')
        lines.append('    }')
        lines.append('}')
        lines.append('')
        lines.append('static void arti_irq_timer(void *opaque)')
        lines.append('{')
        lines.append('    ArtiRtlState *s = opaque;')
        lines.append('    uint64_t before = 0, after = 0;')
        lines.append('    qemu_mutex_lock(&arti_model_lock);')
        lines.append('    arti_rtl_model_skip_stats(&before, NULL, NULL, NULL);')
        lines.append('    arti_update_irqs(s);')
        lines.append('    arti_rtl_model_skip_stats(&after, NULL, NULL, NULL);')
        lines.append('    if (before != UINT64_MAX && before == after)')
        lines.append('        s->irq_poll_ns = MIN(s->irq_poll_ns * 2, ARTI_IRQ_IDLE_NS);')
        lines.append('    else')
        lines.append('        s->irq_poll_ns = ARTI_IRQ_ACTIVE_NS;')
        lines.append('    qemu_mutex_unlock(&arti_model_lock);')
        lines.append('    timer_mod(s->irq_timer, qemu_clock_get_ns(QEMU_CLOCK_HOST) + s->irq_poll_ns);')
        lines.append('}')
        lines.append("")

    if has_display:
        lines.append("#define ARTI_FB_OFFSET 0x{:x}u".format(config.display_framebuffer_offset))
        if gpu_mode:
            lines.append("/* Elaborated maximum. The GPU scanout registers select")
            lines.append(" * the active mode; these only bound the copy buffer. */")
        lines.append("#define ARTI_FB_WIDTH {}u".format(config.display_width))
        lines.append("#define ARTI_FB_HEIGHT {}u".format(config.display_height))
        lines.append("#define ARTI_FB_BPP 32u")
        lines.append("#define ARTI_FB_STRIDE (ARTI_FB_WIDTH * 4u)")
        lines.append("#define ARTI_FB_SIZE 0x{:x}u".format(config.display_framebuffer_size))
        if has_mmio_vram:
            lines.append("#define ARTI_MMIO_EXTENT (ARTI_FB_OFFSET + ARTI_FB_SIZE)")
        if has_guest_scanout:
            lines.append("#define ARTI_SCANOUT_ADDR_REG 0x{:x}u".format(config.display_address_register))
            lines.append("#define ARTI_SCANOUT_STRIDE_REG 0x{:x}u".format(config.display_stride_register))
            if config.display_control_register is not None:
                lines.append("#define ARTI_SCANOUT_CTRL_REG 0x{:x}u".format(config.display_control_register))
            if config.display_width_register is not None:
                lines.append("#define ARTI_SCANOUT_WIDTH_REG 0x{:x}u".format(config.display_width_register))
            if config.display_height_register is not None:
                lines.append("#define ARTI_SCANOUT_HEIGHT_REG 0x{:x}u".format(config.display_height_register))
            if config.display_format_register is not None:
                lines.append("#define ARTI_SCANOUT_FORMAT_REG 0x{:x}u".format(config.display_format_register))
            if config.display_refresh_hz > 0:
                lines.append("#define ARTI_REFRESH_NS {}ull".format(
                    1000000000 // config.display_refresh_hz
                ))
        lines.append("")
        if gpu_mode:
            lines.append("static unsigned arti_mode_width(const ArtiRtlState *s)")
            lines.append("{")
            lines.append("    unsigned width = s->scanout_width;")
            lines.append("    if (width > ARTI_FB_WIDTH)")
            lines.append("        width = ARTI_FB_WIDTH;")
            lines.append("    return width;")
            lines.append("}")
            lines.append("")
            lines.append("static unsigned arti_mode_height(const ArtiRtlState *s)")
            lines.append("{")
            lines.append("    unsigned height = s->scanout_height;")
            lines.append("    if (height > ARTI_FB_HEIGHT)")
            lines.append("        height = ARTI_FB_HEIGHT;")
            lines.append("    return height;")
            lines.append("}")
            lines.append("")
        lines.append("static void arti_gfx_invalidate(void *opaque)")
        lines.append("{")
        lines.append("    ArtiRtlState *s = opaque;")
        lines.append("    s->invalidate = true;")
        lines.append("}")
        lines.append("")
        lines.append("static void arti_dump_scanout_ppm(ArtiRtlState *s);")
        lines.append("")
        lines.append("static bool arti_gfx_update(void *opaque)")
        lines.append("{")
        lines.append("    ArtiRtlState *s = opaque;")
        lines.append("    DisplaySurface *surface = qemu_console_surface(s->con);")
        lines.append("    unsigned y;")
        lines.append("")
        if has_guest_scanout:
            if gpu_mode:
                lines.append("    unsigned width = arti_mode_width(s);")
                lines.append("    unsigned height = arti_mode_height(s);")
            else:
                lines.append("    unsigned width = s->scanout_width ? s->scanout_width : ARTI_FB_WIDTH;")
                lines.append("    unsigned height = s->scanout_height ? s->scanout_height : ARTI_FB_HEIGHT;")
                lines.append("    if (width > ARTI_FB_WIDTH) width = ARTI_FB_WIDTH;")
                lines.append("    if (height > ARTI_FB_HEIGHT) height = ARTI_FB_HEIGHT;")
            lines.append("    if (!s->scanout_enable || !s->scanout_addr || !width || !height)")
            lines.append("        return false;")
            lines.append("    if (surface_width(surface) != width ||")
            lines.append("        surface_height(surface) != height) {")
            lines.append("        qemu_console_resize(s->con, width, height);")
            lines.append("        surface = qemu_console_surface(s->con);")
            lines.append("    }")
            lines.append("    uint32_t *dst;")
            lines.append("    uint32_t src[ARTI_FB_WIDTH];")
            lines.append("    unsigned stride = s->scanout_stride ? s->scanout_stride : (width * 4u);")
            lines.append("    unsigned row_bytes = width * 4u;")
            lines.append("    for (y = 0; y < height; y++) {")
            lines.append("        if (address_space_read(&address_space_memory, s->scanout_addr + y * stride,")
            lines.append("                               MEMTXATTRS_UNSPECIFIED, src, row_bytes) != MEMTX_OK)")
            lines.append("            return false;")
            lines.append("        dst = (uint32_t *)(surface_data(surface) + y * surface_stride(surface));")
            lines.append("        /* QEMU wants a8r8g8b8. RTL format 0 is RGBA, 1 is XRGB. */")
            lines.append("        for (unsigned x = 0; x < width; x++)")
            lines.append("            dst[x] = s->scanout_format == 1 ?")
            lines.append("                (src[x] | 0xff000000u) : ((src[x] >> 8) | (src[x] << 24));")
            lines.append("    }")
        else:
            lines.append("    if (surface_width(surface) != ARTI_FB_WIDTH ||")
            lines.append("        surface_height(surface) != ARTI_FB_HEIGHT) {")
            lines.append("        qemu_console_resize(s->con, ARTI_FB_WIDTH, ARTI_FB_HEIGHT);")
            lines.append("        surface = qemu_console_surface(s->con);")
            lines.append("    }")
            lines.append("    for (y = 0; y < ARTI_FB_HEIGHT; y++) {")
            lines.append("        memcpy(surface_data(surface) + y * surface_stride(surface),")
            lines.append("               s->vram + y * ARTI_FB_STRIDE, ARTI_FB_STRIDE);")
            lines.append("    }")
        lines.append("    qemu_console_update_full(s->con);")
        lines.append("    /* A client can change the scanout GEM without rewriting modeset")
        lines.append("     * registers. Run the opt-in dump matcher on every refresh. */")
        lines.append("    arti_dump_scanout_ppm(s);")
        lines.append("    s->invalidate = false;")
        lines.append("    return true;")
        lines.append("}")
        lines.append("")
        if has_guest_scanout and config.display_refresh_hz > 0:
            lines.append("static void arti_refresh_timer(void *opaque)")
            lines.append("{")
            lines.append("    ArtiRtlState *s = opaque;")
            lines.append("    s->invalidate = true;")
            lines.append("    /* Refresh directly so an idle host window still receives guest updates. */")
            lines.append("    arti_gfx_update(s);")
            lines.append("    timer_mod(s->refresh_timer,")
            lines.append("              qemu_clock_get_ns(QEMU_CLOCK_HOST) + ARTI_REFRESH_NS);")
            lines.append("}")
            lines.append("")
        lines.append("static const GraphicHwOps arti_gfx_ops = {")
        lines.append("    .invalidate = arti_gfx_invalidate,")
        lines.append("    .gfx_update = arti_gfx_update,")
        lines.append("};")
        lines.append("")
        if has_guest_scanout:
            lines.append("/* One-shot PPM dump of a selected enabled scanout.")
            lines.append(" * An optional sample pixel or full-frame RGB match prevents")
            lines.append(" * early console captures. */")
            lines.append("static void arti_dump_scanout_ppm(ArtiRtlState *s)")
            lines.append("{")
            lines.append("    const char *path = getenv(\"ARTI_DISPLAY_DUMP\");")
            lines.append("    const char *enable_env = getenv(\"ARTI_DISPLAY_DUMP_ENABLE\");")
            lines.append("    const char *pixel_env = getenv(\"ARTI_DISPLAY_DUMP_PIXEL\");")
            lines.append("    const char *match_env = getenv(\"ARTI_DISPLAY_DUMP_MATCH\");")
            lines.append("    const char *periodic_env = getenv(\"ARTI_DISPLAY_DUMP_PERIODIC\");")
            lines.append("    int target_enable = enable_env ? atoi(enable_env) : 1;")
            if gpu_mode:
                lines.append("    unsigned width = arti_mode_width(s);")
                lines.append("    unsigned height = arti_mode_height(s);")
            else:
                lines.append("    unsigned width = s->scanout_width ? s->scanout_width : ARTI_FB_WIDTH;")
                lines.append("    unsigned height = s->scanout_height ? s->scanout_height : ARTI_FB_HEIGHT;")
            lines.append("    unsigned stride = s->scanout_stride ? s->scanout_stride : (width * 4u);")
            lines.append("    unsigned y, x;")
            lines.append("    uint32_t src[ARTI_FB_WIDTH];")
            lines.append("    FILE *fp;")
            lines.append("    static bool dumped;")
            lines.append("    static int64_t last_periodic_ns;")
            lines.append("    bool periodic = periodic_env && atoi(periodic_env) != 0;")
            lines.append("    int64_t now_ns;")
            lines.append("")
            lines.append("    if ((!periodic && dumped) || !path || !path[0]) return;")
            lines.append("    now_ns = qemu_clock_get_ns(QEMU_CLOCK_HOST);")
            lines.append("    if (periodic && last_periodic_ns && now_ns - last_periodic_ns < 500000000)")
            lines.append("        return;")
            lines.append("    if (target_enable < 1) target_enable = 1;")
            lines.append("    if (s->scanout_enable_count < (uint32_t)target_enable) return;")
            lines.append("    if (!s->scanout_enable || !s->scanout_addr || !width || !height) return;")
            if not gpu_mode:
                lines.append("    if (width > ARTI_FB_WIDTH) width = ARTI_FB_WIDTH;")
                lines.append("    if (height > ARTI_FB_HEIGHT) height = ARTI_FB_HEIGHT;")
            lines.append("    if (pixel_env && pixel_env[0]) {")
            lines.append("        char *end;")
            lines.append("        unsigned long expected = strtoul(pixel_env, &end, 16);")
            lines.append("        uint32_t sample;")
            lines.append("        uint32_t rgb;")
            lines.append("        if (*end || expected > 0xffffffu || width < 2 || height < 2)")
            lines.append("            return;")
            lines.append("        if (address_space_read(&address_space_memory,")
            lines.append("                               s->scanout_addr + stride + 4u,")
            lines.append("                               MEMTXATTRS_UNSPECIFIED, &sample,")
            lines.append("                               sizeof(sample)) != MEMTX_OK)")
            lines.append("            return;")
            lines.append("        rgb = s->scanout_format == 1 ? (sample & 0xffffffu) :")
            lines.append("              ((sample >> 8) & 0xffffffu);")
            lines.append("        if (rgb != expected) return;")
            lines.append("    }")
            lines.append("    if (match_env && match_env[0] && !periodic) {")
            lines.append("        char *end;")
            lines.append("        unsigned long expected = strtoul(match_env, &end, 16);")
            lines.append("        bool found = false;")
            lines.append("        if (*end || expected > 0xffffffu) return;")
            lines.append("        for (y = 0; y < height && !found; y++) {")
            lines.append("            if (address_space_read(&address_space_memory,")
            lines.append("                                   s->scanout_addr + y * stride,")
            lines.append("                                   MEMTXATTRS_UNSPECIFIED, src,")
            lines.append("                                   width * 4u) != MEMTX_OK)")
            lines.append("                return;")
            lines.append("            for (x = 0; x < width; x++) {")
            lines.append("                uint32_t sample = src[x];")
            lines.append("                uint32_t rgb = s->scanout_format == 1 ? (sample & 0xffffffu) :")
            lines.append("                    ((sample >> 8) & 0xffffffu);")
            lines.append("                if (rgb == expected) { found = true; break; }")
            lines.append("            }")
            lines.append("        }")
            lines.append("        if (!found) return;")
            lines.append("    }")
            lines.append("    fp = fopen(path, \"wb\");")
            lines.append("    if (!fp) return;")
            lines.append("    fprintf(fp, \"P6\\n%u %u\\n255\\n\", width, height);")
            lines.append("    for (y = 0; y < height; y++) {")
            lines.append("        if (address_space_read(&address_space_memory,")
            lines.append("                               s->scanout_addr + y * stride,")
            lines.append("                               MEMTXATTRS_UNSPECIFIED, src,")
            lines.append("                               width * 4u) != MEMTX_OK) {")
            lines.append("            fclose(fp);")
            lines.append("            unlink(path);")
            lines.append("            return;")
            lines.append("        }")
            lines.append("        for (x = 0; x < width; x++) {")
            lines.append("            /* RTL format 0 is RGBA, 1 is XRGB. */")
            lines.append("            uint32_t px = src[x];")
            lines.append("            unsigned char rgb[3] = {")
            lines.append("                (unsigned char)(px >> (s->scanout_format == 1 ? 16 : 24)),")
            lines.append("                (unsigned char)(px >> (s->scanout_format == 1 ? 8 : 16)),")
            lines.append("                (unsigned char)(px >> (s->scanout_format == 1 ? 0 : 8))")
            lines.append("            };")
            lines.append("            fwrite(rgb, 1, 3, fp);")
            lines.append("        }")
            lines.append("    }")
            lines.append("    fclose(fp);")
            lines.append("    dumped = !periodic;")
            lines.append("    last_periodic_ns = now_ns;")
            lines.append("    warn_report(\"ARTI DISPLAY DUMP PASS: wrote %s (%ux%u, enable %u)\",")
            lines.append("                path, width, height, s->scanout_enable_count);")
            lines.append("}")
            lines.append("")
            lines.append("static void arti_scanout_sideband(ArtiRtlState *s)")
            lines.append("{")
            lines.append("    s->invalidate = true;")
            lines.append("    arti_dump_scanout_ppm(s);")
            lines.append("}")
            lines.append("")

    lines.append("static uint64_t arti_read(void *opaque, hwaddr offset, unsigned size)")
    lines.append("{")
    if has_display or has_irq:
        lines.append("    ArtiRtlState *s = opaque;")
    lines.append("    uint64_t data = 0;")
    if has_mmio_vram:
        lines.append("    if (offset >= ARTI_FB_OFFSET &&")
        lines.append("        offset + size <= ARTI_FB_OFFSET + ARTI_FB_SIZE) {")
        lines.append("        memcpy(&data, s->vram + (offset - ARTI_FB_OFFSET), size);")
        lines.append("        return data;")
        lines.append("    }")
    lines.append("    qemu_mutex_lock(&arti_model_lock);")
    if has_irq:
        lines.append("    arti_irq_wake(s);")
    lines.append("    if (arti_rtl_model_read(offset, &data, size) != 0) {")
    if has_irq:
        lines.append("        arti_update_irqs(s);")
    lines.append("        qemu_mutex_unlock(&arti_model_lock);")
    lines.append("        return 0;")
    lines.append("    }")
    if has_irq:
        lines.append("    arti_update_irqs(s);")
    lines.append("    qemu_mutex_unlock(&arti_model_lock);")
    lines.append("    return data;")
    lines.append("}")
    lines.append("static void arti_write(void *opaque, hwaddr offset, uint64_t value, unsigned size)")
    lines.append("{")
    if has_display:
        lines.append("    ArtiRtlState *s = opaque;")
    if has_mmio_vram:
        lines.append("    if (offset >= ARTI_FB_OFFSET &&")
        lines.append("        offset + size <= ARTI_FB_OFFSET + ARTI_FB_SIZE) {")
        lines.append("        memcpy(s->vram + (offset - ARTI_FB_OFFSET), &value, size);")
        lines.append("        s->invalidate = true;")
        lines.append("        return;")
        lines.append("    }")
    if has_guest_scanout:
        lines.append("    if (offset == ARTI_SCANOUT_ADDR_REG && size == 4) {")
        lines.append("        s->scanout_addr = (uint32_t)value;")
        lines.append("        arti_scanout_sideband(s);")
        lines.append("    } else if (offset == ARTI_SCANOUT_STRIDE_REG && size == 4) {")
        lines.append("        s->scanout_stride = (uint32_t)value;")
        lines.append("        arti_scanout_sideband(s);")
        if config.display_control_register is not None:
            lines.append("    } else if (offset == ARTI_SCANOUT_CTRL_REG && size == 4) {")
            lines.append("        bool was_enabled = s->scanout_enable;")
            lines.append("        s->scanout_enable = !!(value & 1u);")
            lines.append("        if (!was_enabled && s->scanout_enable)")
            lines.append("            s->scanout_enable_count++;")
            lines.append("        arti_scanout_sideband(s);")
        if config.display_width_register is not None:
            lines.append("    } else if (offset == ARTI_SCANOUT_WIDTH_REG && size == 4) {")
            lines.append("        s->scanout_width = (uint32_t)value;")
            lines.append("        arti_scanout_sideband(s);")
        if config.display_height_register is not None:
            lines.append("    } else if (offset == ARTI_SCANOUT_HEIGHT_REG && size == 4) {")
            lines.append("        s->scanout_height = (uint32_t)value;")
            lines.append("        arti_scanout_sideband(s);")
        if config.display_format_register is not None:
            lines.append("    } else if (offset == ARTI_SCANOUT_FORMAT_REG && size == 4) {")
            lines.append("        s->scanout_format = (uint32_t)value;")
            lines.append("        arti_scanout_sideband(s);")
        lines.append("    }")
    elif has_irq and not has_display:
        lines.append("    ArtiRtlState *s = opaque;")
    lines.append("    qemu_mutex_lock(&arti_model_lock);")
    if has_irq:
        lines.append("    arti_irq_wake(s);")
    lines.append("    arti_rtl_model_write(offset, value, size);")
    if has_irq:
        lines.append("    arti_update_irqs(s);")
    lines.append("    qemu_mutex_unlock(&arti_model_lock);")
    lines.append("}")
    lines.append("static const MemoryRegionOps arti_ops = {")
    lines.append("    .read = arti_read, .write = arti_write,")
    lines.append("    .endianness = DEVICE_LITTLE_ENDIAN,")
    lines.append("    .valid = { .min_access_size = 1, .max_access_size = 8 },")
    lines.append("};")
    lines.append("static void arti_realize(DeviceState *dev, Error **errp)")
    lines.append("{")
    lines.append("    ArtiRtlState *s = ARTI_RTL(dev);")
    lines.append("    qemu_mutex_init(&arti_model_lock);")
    lines.append("    arti_rtl_model_init();")
    lines.append("    arti_rtl_model_set_memory_callbacks(arti_guest_read, arti_guest_write);")
    if has_mmio_vram:
        lines.append("    s->vram = g_malloc0(ARTI_FB_SIZE);")
    if has_guest_scanout:
        lines.append("    s->scanout_addr = 0;")
        if gpu_mode:
            lines.append("    s->scanout_stride = 0;")
            lines.append("    s->scanout_width = 0;")
            lines.append("    s->scanout_height = 0;")
        else:
            lines.append("    s->scanout_stride = ARTI_FB_STRIDE;")
            lines.append("    s->scanout_width = ARTI_FB_WIDTH;")
            lines.append("    s->scanout_height = ARTI_FB_HEIGHT;")
        lines.append("    s->scanout_format = 0;")
        lines.append("    s->scanout_enable_count = 0;")
        # Without a control register, BASE writes alone enable scanout (legacy).
        lines.append("    s->scanout_enable = {};".format(
            "false" if config.display_control_register is not None else "true"
        ))
    lines.append("    memory_region_init_io(&s->mmio, OBJECT(s), &arti_ops, s,")
    if has_mmio_vram:
        lines.append("                          TYPE_ARTI_RTL, ARTI_MMIO_EXTENT);")
    else:
        lines.append("                          TYPE_ARTI_RTL, ARTI_MMIO_SIZE);")
    if has_irq:
        lines.append("    for (int i = 0; i < {}; i++) {{".format(irq_count))
        lines.append("        sysbus_init_irq(SYS_BUS_DEVICE(dev), &s->irq[i]);")
        lines.append("        s->irq_prev[i] = -1;")
        lines.append("    }")
        lines.append("    s->irq_poll_ns = ARTI_IRQ_ACTIVE_NS;")
        lines.append("    s->irq_timer = timer_new_ns(QEMU_CLOCK_HOST, arti_irq_timer, s);")
        lines.append("    timer_mod(s->irq_timer, qemu_clock_get_ns(QEMU_CLOCK_HOST) + {});".format(poll_ns))
    lines.append("    sysbus_init_mmio(SYS_BUS_DEVICE(dev), &s->mmio);")
    if has_display:
        lines.append("    s->con = qemu_graphic_console_create(dev, 0, &arti_gfx_ops, s);")
        if has_guest_scanout and config.display_refresh_hz > 0:
            lines.append("    s->refresh_timer = timer_new_ns(QEMU_CLOCK_HOST,")
            lines.append("                                   arti_refresh_timer, s);")
            lines.append("    timer_mod(s->refresh_timer,")
            lines.append("              qemu_clock_get_ns(QEMU_CLOCK_HOST) + ARTI_REFRESH_NS);")
    lines.append("}")
    if has_mmio_vram:
        lines.append("static void arti_unrealize(DeviceState *dev)")
        lines.append("{")
        lines.append("    ArtiRtlState *s = ARTI_RTL(dev);")
        lines.append("    g_free(s->vram);")
        lines.append("}")
    lines.append("static void arti_class_init(ObjectClass *klass, const void *data)")
    lines.append("{")
    lines.append("    DeviceClass *dc = DEVICE_CLASS(klass);")
    lines.append("    dc->realize = arti_realize;")
    if has_mmio_vram:
        lines.append("    dc->unrealize = arti_unrealize;")
    lines.append("}")
    lines.append("static const TypeInfo arti_info = {")
    lines.append("    .name = TYPE_ARTI_RTL, .parent = TYPE_SYS_BUS_DEVICE,")
    lines.append("    .instance_size = sizeof(ArtiRtlState), .class_init = arti_class_init,")
    lines.append("};")
    lines.append("static void arti_register_types(void) { type_register_static(&arti_info); }")
    lines.append("type_init(arti_register_types)")

    return "\n".join(lines) + "\n"
