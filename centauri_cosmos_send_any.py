# /// script
# requires-python = ">=3.10"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Centauri COSMOS Send"
# description = "For the Elegoo Centauri Carbon on COSMOS firmware: pick which Canvas lane each filament uses when you hit Send Print, plus per-print options: quick resonance check, bed mesh, purge old filament and timelapse."
# author = "Red Beard Custom Printing"
# version = "1.9.0"
# ///
import json
import os
import shutil
import re
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

try:
    import orca
except ImportError:
    orca = None

MAX_JOB_BYTES = 1024 * 1024 * 1024
VERSION = "v1.9.0"
WINDOW_LOAD_SECONDS = 20  # the setup page must ask for the printer within this
WINDOW_IDLE_SECONDS = 600  # a window nobody answers is closed after this
JOB_WINDOW_BYTES = 4 * 1024 * 1024  # read_job looks at this much of each end of a big file
WINDOW_BYTES = 65536  # how much of each end of a file the firmware reads
TOOL_COUNT = 4
FRAME_COMMAND = "TIMELAPSE_TAKE_FRAME"
NOTE = "; Centauri COSMOS Send: options for this print"
MESH_COMMAND = "BED_MESH_CALIBRATE"  # COSMOS homes, heats and probes by itself, so it goes before PRINT_START
PURGE_COMMAND = "PURGE"  # COSMOS macro: purges into the waste tray, then cleans the nozzle
# switch, C5_PRINT_START parameter, label
OPTIONS = ()  # the OpenCreator start switches don't exist on COSMOS
COSMOS_SETTINGS = "gcode_macro _COSMOS_SETTINGS"
BUSY_STATES = {"printing", "paused"}


class SetupError(RuntimeError):
    pass


def log(message):
    """centauri_cosmos_send.log, next to the plugin. Orca's own log leaves this out by default."""
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "centauri_cosmos_send.log")
        if os.path.exists(path) and os.path.getsize(path) > 1024 * 1024:
            os.remove(path)
        with open(path, "a", encoding="utf-8") as out:
            out.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except OSError:
        pass


# --- the file


def _slot_list(key, *sources):
    for source in sources:
        found = None
        for found in re.finditer(r"^[ \t]*;[ \t]*" + key + r"[ \t]*=[ \t]*([^\r\n]*)", source, re.M):
            pass
        if found:
            values = []
            for value in found.group(1).split(","):
                try:
                    values.append(float(value))
                except ValueError:
                    values.append(0.0)
            return values
    return []


def start_command(header, footer=""):
    """The C5_PRINT_START the firmware would generate for this file. It has to stay
    in step with creator5_start_command in Kalico's virtual_sdcard.py."""
    tool = 0
    tool_seen = False
    hotend = bed = preheat = first_layer = chamber = None
    for raw in header.splitlines():
        meta = re.match(r"^\s*;\s*first_layer_height\s*=\s*([0-9.]+)", raw, re.I)
        if meta and first_layer is None:
            first_layer = float(meta.group(1))
        line = raw.split(";", 1)[0].strip()
        match = re.match(r"^T([0-3])(?:\s|$)", line, re.I)
        if match and not tool_seen:
            tool, tool_seen = int(match.group(1)), True
        match = re.match(r"^AFC_SELECT_TOOL\s+TOOL=extruder([0-3]?)\b", line, re.I)
        if match and not tool_seen:
            tool, tool_seen = int(match.group(1) or 0), True
        match = re.match(r"^M(104|109|140|190)\b.*?\bS\s*([0-9.]+)", line, re.I)
        if match and match.group(1) in ("104", "109"):
            value = float(match.group(2))
            if value > 0:
                if match.group(1) == "109" and hotend is None:
                    hotend = value
                elif match.group(1) == "104" and preheat is None:
                    preheat = value
        elif match and bed is None and match.group(1) in ("140", "190"):
            value = float(match.group(2))
            if value > 0:
                bed = value
        match = re.match(r"^M(141|191)\b.*?\bS\s*([0-9.]+)", line, re.I)
        if match and chamber is None and float(match.group(2)) > 0:
            chamber = float(match.group(2))
    if hotend is None:
        hotend = preheat
    material_header = header
    if len(header) >= WINDOW_BYTES and not header.endswith(("\n", "\r")):
        material_header = header.rpartition("\n")[0]
    # Like the firmware: with no M104/M109 near the start, use the slicer's first-layer
    # temperature for the tool that prints first.
    temps = _slot_list(r"nozzle_temperature_initial_layer", footer, material_header)
    if hotend is None and tool < len(temps) and temps[tool] > 0:
        hotend = temps[tool]
    if hotend is None:
        raise SetupError("No hotend temperature found near the start of the G-code.")
    materials = ()
    for source in (footer, material_header):
        found = None
        for found in re.finditer(r"^[ \t]*;[ \t]*filament_type[ \t]*=[ \t]*([^\r\n]*)", source, re.M):
            pass
        if found:
            materials = found.group(1).split(";", 4)
            break
    command = "C5_PRINT_START TOOL=%d HOTEND=%g BED=%g" % (tool, hotend, bed or 0.0)
    if first_layer is not None:
        command += " FIRST_LAYER_HEIGHT=%g" % first_layer
    for index in range(TOOL_COUNT):
        material = "UNKNOWN"
        if index < len(materials):
            value = materials[index].strip()
            if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                value = value[1:-1].strip()
            if re.fullmatch(r"[A-Za-z0-9+_./-]+", value):
                material = value.upper()
        command += " MATERIAL%d=%s" % (index, material)
    used = _slot_list(r"filament used \[mm\]", footer, material_header)
    tools = [index for index, value in enumerate(used[:TOOL_COUNT]) if value > 0]
    if tools:
        command += " USED_TOOLS=%s" % ",".join(map(str, tools))
    for index in tools:
        if index != tool and index < len(temps) and temps[index] > 0:
            command += " HOTEND%d=%g" % (index, temps[index])
    idle = _slot_list(r"idle_temperature", footer, material_header)
    for index, value in enumerate(idle[:TOOL_COUNT]):
        if value > 0:
            command += " IDLE%d=%g" % (index, value)
    if chamber is None:
        temps = _slot_list(r"chamber_temperature", footer, material_header)
        active = _slot_list(r"activate_chamber_temp_control", footer, material_header)
        chamber = max([temps[index] for index in (tools or [tool])
                       if index < len(temps) and (index >= len(active) or active[index] > 0)] or [0.0])
    if chamber > 0:
        command += " CHAMBER=%g" % chamber
    return command


def with_parameters(command, overrides):
    for name, value in overrides.items():
        command = re.sub(r"\s+" + name + r"=\S+", "", command, flags=re.I)
        command += " %s=%g" % (name, value)
    return command


def read_ends(path):
    with open(path, "rb") as stream:
        header = stream.read(WINDOW_BYTES).decode("utf-8", "replace")
        size = os.path.getsize(path)
        offset = max(0, size - WINDOW_BYTES)
        stream.seek(max(0, offset - 1))
        at_line_start = not offset or stream.read(1) == b"\n"
        footer = stream.read(WINDOW_BYTES).decode("utf-8", "replace")
    if not at_line_start:
        footer = footer.partition("\n")[2]
    return header, footer


def _split_list(value, separator=None):
    if value is None:
        return []
    parts = value.split(separator) if separator else re.split(r"[;,]", value)
    return [part.strip().strip("\"'") for part in parts]


def _number(values, index):
    try:
        return float(values[index])
    except (IndexError, ValueError):
        return 0.0


BED_KEYS = (("textured cool", "textured_cool_plate_temp_initial_layer"), ("textured", "textured_plate_temp_initial_layer"),
            ("cool", "cool_plate_temp_initial_layer"), ("engineering", "eng_plate_temp_initial_layer"),
            ("high temp", "hot_plate_temp_initial_layer"))


def _bed_temperature(stats):
    """The first-layer bed temperature for the plate type the file was sliced for, or 0."""
    plate = (stats.get("curr_bed_type") or "").lower()
    keys = [key for word, key in BED_KEYS if word in plate] + [key for _, key in BED_KEYS] + ["bed_temperature_initial_layer_single"]
    for key in keys:
        value = _number(_split_list(stats.get(key)), 0)
        if value > 0:
            return value
    return 0


def read_job(path, name=""):
    """What the setup window shows, from the slicer's comments in the working file."""
    if os.path.getsize(path) > MAX_JOB_BYTES:
        raise SetupError("The G-code is too large to set up.")
    stats = {}
    tool_lines = set()
    has_frames = False
    layer_marks = 0
    thumbnail, thumb_area = None, 0
    # A big multi-colour file runs to hundreds of MB, and this runs on Orca's UI thread, so
    # only the two ends are read: the slicer's settings, thumbnails and print totals sit there,
    # and the first and last layers show whether the file already has timelapse frames.
    size = os.path.getsize(path)
    with open(path, "rb") as stream:
        if size <= 2 * JOB_WINDOW_BYTES:
            chunks = [stream.read()]
        else:
            head = stream.read(JOB_WINDOW_BYTES)
            head = head.rpartition(b"\n")[0] or head
            stream.seek(size - JOB_WINDOW_BYTES)
            tail = stream.read(JOB_WINDOW_BYTES).partition(b"\n")[2]
            chunks = [head, tail]
    for chunk in chunks:
        collecting, area = None, 0
        for line in chunk.decode("utf-8", "replace").splitlines():
            text = line.strip()
            if not text:
                continue
            if text[0] != ";":
                upper = text.split(";", 1)[0].strip().upper()
                if upper == FRAME_COMMAND:
                    has_frames = True
                else:
                    match = re.match(r"^T([0-9]+)$", upper)
                    if match:
                        tool_lines.add(int(match.group(1)))
                continue
            begin = re.match(r"^;\s*thumbnail begin (\d+)[x ](\d+)", text)
            if begin:
                area = int(begin.group(1)) * int(begin.group(2))
                collecting = [] if area > thumb_area else None
                continue
            if re.match(r"^;\s*thumbnail end", text):
                if collecting is not None:
                    thumbnail, thumb_area = "".join(collecting), area
                collecting = None
                continue
            if collecting is not None:
                collecting.append(text[1:].strip())
                continue
            if re.match(r"^;\s*(?:LAYER_CHANGE|CHANGE_LAYER)\s*$", text):
                layer_marks += 1
            match = re.match(r"^;\s*([^=:]{1,80}?)\s*[=:]\s*(.*)$", text)
            if match:
                stats[match.group(1)] = match.group(2).strip()
    types = _split_list(stats.get("filament_type"), ";")
    colours = _split_list(stats.get("filament_colour") or stats.get("extruder_colour"), ";")
    lengths = _split_list(stats.get("filament used [mm]"), ",")
    grams = _split_list(stats.get("filament used [g]"), ",")
    used = [i for i in range(len(lengths)) if _number(lengths, i) > 0] or sorted(tool_lines) or [0]
    tools = [{
        "tool": i,
        "material": types[i] if i < len(types) else "",
        "colour": colours[i] if i < len(colours) else "",
        "grams": _number(grams, i),
    } for i in used if i < TOOL_COUNT]
    nozzles = _split_list(stats.get("nozzle_temperature_initial_layer") or stats.get("nozzle_temperature"))
    for entry in tools:
        entry["nozzle"] = _number(nozzles, entry["tool"]) if len(nozzles) > 1 else _number(nozzles, 0)
    layers = int(_number([stats.get("total layer number")], 0)) or None
    changes = stats.get("total filament change")
    return {
        "name": name or os.path.basename(path),
        "tools": tools,
        "grams": round(sum(entry["grams"] for entry in tools), 1),
        "layers": layers,
        "changes": int(_number([changes], 0)) if changes is not None else None,
        "bed": _bed_temperature(stats),
        "time": stats.get("estimated printing time (normal mode)") or stats.get("model printing time") or "",
        "thumbnail": thumbnail,
        "has_frames": has_frames,
        "layer_marks": layer_marks,
    }


def rewrite_job(source, target, timelapse, mesh=False, purge=None):
    """Copies source to target with the print's extra start steps, adding (timelapse True)
    or removing (False) the layer frames. None leaves frames as they are."""
    header, footer = read_ends(source)
    start_match = re.search(r"^[ \t]*PRINT_START\b[^\r\n;]*", header, re.I | re.M)
    if (mesh or purge is not None) and start_match is None:
        raise SetupError("This G-code doesn't call PRINT_START, so the bed mesh and purge have nowhere to go. "
                         "Slice it with the COSMOS profile.")
    bed = re.search(r"\bBED=([0-9.]+)", start_match.group(0), re.I) if start_match else None
    mesh_line = MESH_COMMAND + (" BED_TEMP=" + bed.group(1) if bed else "")
    purge_line = None if purge is None else PURGE_COMMAND + (" PURGE_LENGTH=" + purge if purge else "")
    mark = None
    if timelapse:
        mark = b";LAYER_CHANGE" if re.search(rb"^;\s*LAYER_CHANGE\s*$", _all_marks(source), re.M) else b"; CHANGE_LAYER"
    mesh_pending = bool(mesh or purge is not None)
    with open(source, "rb") as reader, open(target, "wb") as writer:
        for line in reader:
            stripped = line.strip()
            if mesh_pending and re.match(rb"^PRINT_START\b", stripped, re.I):
                # The mesh is made before PRINT_START, which then loads it. The purge goes
                # after it, once PRINT_START has picked the tool and heated the nozzle.
                mesh_pending = False
                ending = line[len(line.rstrip(b"\r\n")):] or b"\n"
                if mesh:
                    writer.write(mesh_line.encode() + ending)
                writer.write(line if line.endswith((b"\n", b"\r")) else line + ending)
                if purge_line:
                    writer.write(purge_line.encode() + ending)
                continue
            elif timelapse is False and stripped.split(b";", 1)[0].strip().upper() == FRAME_COMMAND.encode():
                continue
            elif mark and re.sub(rb"\s", b"", stripped) == re.sub(rb"\s", b"", mark):
                writer.write(FRAME_COMMAND.encode() + (b"\r\n" if line.endswith(b"\r\n") else b"\n"))
            writer.write(line)
            # Only PRINT_START and the timelapse frames are ever changed. Once PRINT_START is done
            # and no frames are being added or removed, the rest is a plain copy.
            if not mesh_pending and timelapse is None:
                shutil.copyfileobj(reader, writer, 4 * 1024 * 1024)
                break


def _all_marks(path):
    found = []
    with open(path, "rb") as reader:
        for line in reader:
            if line.startswith(b";") and b"CHANGE" in line and len(line) < 40:
                found.append(line.strip())
    return b"\n".join(found)


def replace_contents(path, prepared):
    """Orca keeps using this path, so it's written over rather than swapped. The original is
    kept in a temporary copy on disk, not in memory, so a failed write can be put back."""
    backup = prepared + ".orig"
    shutil.copyfile(path, backup)
    try:
        with open(prepared, "rb") as source, open(path, "wb") as target:
            shutil.copyfileobj(source, target, 1024 * 1024)
    except OSError:
        shutil.copyfile(backup, path)
        raise
    finally:
        if os.path.exists(backup):
            os.remove(backup)


# --- the printer


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # the API key stays with this host
        return None


class Moonraker:
    def __init__(self, address, api_key=""):
        address = address.strip().strip('"').rstrip("/")
        if "://" not in address:
            address = "http://" + address
        parts = urllib.parse.urlsplit(address)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise SetupError("The printer address isn't valid: " + address)
        self.base = address
        self.api_key = api_key.strip()
        # The printer is on the local network. Proxy settings (http_proxy variables, or macOS/Windows system proxies) would send it elsewhere.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    def _call(self, path, body=None, timeout=6):
        request = urllib.request.Request(self.base + path, method="POST" if body is not None else "GET")
        if self.api_key:
            request.add_header("X-Api-Key", self.api_key)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(request, data, timeout=timeout) as response:
                return json.loads(response.read().decode()).get("result")
        except urllib.error.HTTPError as error:
            detail = ""
            try:
                detail = json.loads(error.read().decode())["error"]["message"]
            except (ValueError, KeyError, TypeError):
                pass
            raise SetupError(detail or "The printer answered HTTP %d." % error.code)
        except (OSError, ValueError) as error:
            raise SetupError("Can't reach the printer: %s" % error)

    def query(self, names):
        path = "/printer/objects/query?" + "&".join(urllib.parse.quote(name) for name in names)
        return self._call(path)["status"]

    def script(self, lines, timeout=30):
        if lines:
            self._call("/printer/gcode/script", {"script": "\n".join(lines)}, timeout=timeout)

    def timelapse(self):
        try:
            return self._call("/machine/timelapse/settings")
        except SetupError:
            return None

    def queues_uploads(self):
        try:
            config = self._call("/server/config")["config"]
            return bool(config["file_manager"]["queue_gcode_uploads"])
        except (SetupError, KeyError, TypeError):
            return False

    def enable_timelapse(self):
        self._call("/machine/timelapse/settings?enabled=True&mode=layermacro", {})

    def snapshot(self):
        objects = self._call("/printer/objects/list")["objects"]
        pins = {switch: "output_pin " + switch for switch, _, _ in OPTIONS if "output_pin " + switch in objects}
        wanted = ["webhooks", "print_stats", "idle_timeout", "AFC", COSMOS_SETTINGS]
        status = self.query([name for name in wanted if name in objects] + list(pins.values()))
        afc = status.get("AFC")
        lanes = []
        if afc:
            names = {}
            for lane in afc.get("lanes") or []:
                for prefix in ("AFC_lane ", "AFC_stepper "):
                    if prefix + lane in objects:
                        names[lane] = prefix + lane
                        break
            details = self.query(list(names.values())) if names else {}
            for lane, obj in names.items():
                info = details.get(obj) or {}
                maps = info.get("map") or []
                lanes.append({
                    "name": lane,
                    "extruder": info.get("extruder") or "",
                    "material": info.get("material") or "",
                    "colour": info.get("color") or "",
                    "filled": bool(info.get("prep") or info.get("load") or info.get("tool_loaded")),
                    "maps": [maps] if isinstance(maps, str) else list(maps),
                })
        return {
            "klippy": (status.get("webhooks") or {}).get("state", ""),
            "state": (status.get("print_stats") or {}).get("state", ""),
            "busy": (status.get("idle_timeout") or {}).get("state") == "Printing",
            "afc": afc is not None,
            "afc_error": bool(afc and afc.get("error_state")),
            "bypass": bool(afc and afc.get("bypass_state")),
            "share": bool(afc and afc.get("multiple_tool_mapping")),
            "lanes": lanes,
            "switches": {switch: float((status.get(obj) or {}).get("value", 0)) >= 0.5
                         for switch, obj in pins.items()},
            "timelapse": self.timelapse(),
            "queue_uploads": self.queues_uploads(),
            "mesh_ok": "gcode_macro BED_MESH_CALIBRATE" in objects,
            "purge_ok": "gcode_macro PURGE" in objects,
            "adaptive_mesh": str((status.get(COSMOS_SETTINGS) or {}).get("adaptive_mesh", "")).lower() == "true",
        }


def is_printing(snap):
    return snap["state"] in BUSY_STATES or snap["busy"]


def blocked_reason(snap):
    if snap["klippy"] != "ready":
        return "Klipper isn't ready."
    if is_printing(snap):
        return "The printer is busy."
    if snap["afc_error"]:
        return "AFC has an error. Clear it on the printer first."
    return ""


def lane_for_tool(snap, tool):
    for lane in snap["lanes"]:
        if "T%d" % tool in lane["maps"]:
            return lane["name"]
    return None


def current_mapping(snap, tools):
    return {str(t["tool"]): lane_for_tool(snap, t["tool"]) for t in tools}


def _rgb(colour):
    text = (colour or "").lstrip("#")
    if len(text) == 3:
        text = "".join(c * 2 for c in text)
    try:
        return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def _distance(a, b):
    a, b = _rgb(a), _rgb(b)
    if a is None or b is None:
        return 500.0
    return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


def _same_material(a, b):
    family = lambda value: re.sub(r"[^A-Z0-9]", "", (value or "").upper())
    return family(a) == family(b)


def auto_mapping(snap, tools):
    """The closest loaded lane for each tool: the material first, then the colour."""
    free = [lane for lane in snap["lanes"] if lane["filled"]]
    mapping = current_mapping(snap, tools)
    for tool in tools:
        if not free:
            break
        best = min(free, key=lambda lane: (not _same_material(tool["material"], lane["material"]),
                                           _distance(tool["colour"], lane["colour"])))
        mapping[str(tool["tool"])] = best["name"]
        if not snap["share"]:
            free.remove(best)
    return mapping


def plan_mapping(snap, tools, mapping):
    """SET_MAP commands to reach the mapping, and anything that blocks the print."""
    if not snap["afc"] or snap["bypass"]:
        return [], []
    lanes = {lane["name"]: lane for lane in snap["lanes"]}
    errors = []
    chosen = {}
    for tool in tools:
        name = mapping.get(str(tool["tool"]))
        if name not in lanes:
            errors.append("T%d has no lane." % tool["tool"])
        elif not lanes[name]["filled"]:
            errors.append("T%d: %s has no filament." % (tool["tool"], name))
        elif name in chosen and not snap["share"]:
            errors.append("%s can't feed both T%d and T%d." % (name, chosen[name], tool["tool"]))
        chosen.setdefault(name, tool["tool"])
    if errors:
        return [], errors
    # SET_MAP swaps when a lane can only hold one tool, so each step sees the last
    state = {lane["name"]: list(lane["maps"]) for lane in snap["lanes"]}
    lines = []
    for tool in tools:
        wanted = mapping[str(tool["tool"])]
        tag = "T%d" % tool["tool"]
        if tag in state[wanted]:
            continue
        lines.append("SET_MAP LANE=%s MAP=%s" % (wanted, tag))
        holder = next((name for name, maps in state.items() if tag in maps), None)
        if holder and not snap["share"]:
            state[holder] = list(state[wanted])
            state[wanted] = [tag]
        else:
            if holder:
                state[holder].remove(tag)
            state[wanted].append(tag)
    return lines, []


def apply_setup(client, job, path, request, say=None):
    """Everything on the printer goes first, and the file changes last, so a failure
    leaves the job as Orca made it. Map changes stay on the printer, as they do from
    the printer's own mapping screen."""
    snap = client.snapshot()
    reason = blocked_reason(snap)
    if reason:
        raise SetupError(reason)
    tools = job["tools"]
    mapping = request.get("mapping") or {}
    lines, errors = plan_mapping(snap, tools, mapping)
    if errors:
        raise SetupError(" ".join(errors))
    if (request.get("options") or {}).get("quick_shaper"):
        quick_resonance(client, say or (lambda text: None))
    wanted = request.get("timelapse")
    timelapse = None
    settings = snap["timelapse"]
    if settings is not None and wanted is not None:
        if wanted and not job["has_frames"]:
            if not job["layer_marks"]:
                raise SetupError("This file has no layer change markers for a timelapse.")
            timelapse = True
        elif not wanted and job["has_frames"]:
            timelapse = False
    prepared = None
    try:
        chosen = request.get("options") or {}
        mesh = bool(chosen.get("bed_mesh")) and snap["mesh_ok"]
        purge = None
        if chosen.get("purge") and snap["purge_ok"]:
            purge = str(chosen.get("purge_length") or "").strip()
            if purge:
                try:
                    if not 1 <= float(purge) <= 1000:
                        raise ValueError
                except ValueError:
                    raise SetupError("The purge length must be a number from 1 to 1000 mm.")
        if timelapse is not None or mesh or purge is not None:
            handle, prepared = tempfile.mkstemp(suffix=".gcode", dir=os.path.dirname(path) or None)
            os.close(handle)
            rewrite_job(path, prepared, timelapse, mesh, purge)
        if settings is not None and wanted and not (settings.get("enabled") and settings.get("mode") == "layermacro"):
            client.enable_timelapse()
        client.script(lines)
        if lines:
            after = client.snapshot()
            for tool in tools:
                if lane_for_tool(after, tool["tool"]) != mapping[str(tool["tool"])]:
                    raise SetupError("The printer didn't take the mapping for T%d. Nothing was changed in the file." % tool["tool"])
        if prepared:
            replace_contents(path, prepared)
    finally:
        if prepared and os.path.exists(prepared):
            os.remove(prepared)


# The same steps COSMOS runs in its own "Calibrate all" (calibration.cfg), minus the extruder PID,
# load cell and bed mesh parts. The wake-up reads are for whichever accelerometer chip is fitted.
RESONANCE_LONG = 900  # seconds one step may take; a shaper sweep is a few minutes


# The quick check for one print: a faster, narrower sweep than COSMOS's own calibration. The result is
# read from the console and set for this session only (SET_INPUT_SHAPER), so nothing is saved and
# Klipper doesn't restart. The saved values come back at the next restart.
QUICK_SWEEP = "FREQ_START=20 FREQ_END=90 HZ_PER_SEC=2"  # Klipper caps HZ_PER_SEC at 2.0
SHAPER_LINE = re.compile(r"shaper_type_([xy])\s*=\s*(\w+)\s*,\s*shaper_freq_\1\s*=\s*([0-9.]+)\s*Hz", re.I)


def _shaper_results(client, axis):
    store = client._call("/server/gcode_store?count=200")["gcode_store"]
    found = {}
    for entry in store:
        match = SHAPER_LINE.search(str(entry.get("message", "")))
        if match and match.group(1).upper() == axis:
            found[entry.get("time")] = (match.group(2).lower(), float(match.group(3)))
    return found


def quick_resonance(client, say):
    """Measures X and Y quickly and applies the result to the running printer only."""
    try:
        settings = client._call("/printer/objects/query?configfile=settings", timeout=30)["status"]["configfile"]["settings"]
    except (SetupError, KeyError, TypeError) as error:
        raise SetupError("Couldn't read the printer config to check for a resonance tester: %s" % error)
    if "resonance_tester" not in settings:
        raise SetupError("This printer has no resonance tester set up, so there is nothing to measure with.")
    chips = [chip for chip in ("lis2dw", "lis3dh") if chip in settings]
    say("Homing for the resonance check...")
    try:
        client.script(["RUN_SHELL_COMMAND CMD=CAMERA_STOP"], timeout=30)
    except SetupError as error:
        log("quick resonance: camera stop skipped: %s" % error)
    results = {}
    try:
        client.script(["G28", "M400"], timeout=RESONANCE_LONG)
        for chip in chips:
            client.script(["ACCELEROMETER_DEBUG_READ CHIP=%s REG=0x0F" % chip])
        client.script(["G4 P500"])
        for axis in ("X", "Y"):
            say("Measuring the %s axis..." % axis)
            before = set(_shaper_results(client, axis))
            client.script(["SHAPER_CALIBRATE AXIS=%s FORCE_SHAPER=mzv %s" % (axis, QUICK_SWEEP), "G4 P500"],
                          timeout=RESONANCE_LONG)
            new = {k: v for k, v in _shaper_results(client, axis).items() if k not in before}
            if not new:
                raise SetupError("The %s axis test finished but its result wasn't in the printer console. "
                                 "Nothing was changed." % axis)
            results[axis] = new[max(new)]
    finally:
        try:
            client.script(["RUN_SHELL_COMMAND CMD=CAMERA_START"], timeout=30)
        except SetupError as error:
            log("quick resonance: camera start skipped: %s" % error)
    for axis, (kind, freq) in results.items():
        if not 10 <= freq <= 150:
            raise SetupError("The %s axis result (%.1f Hz) looks wrong, so it wasn't applied." % (axis, freq))
    client.script(["SET_INPUT_SHAPER SHAPER_TYPE_X=%s SHAPER_FREQ_X=%g SHAPER_TYPE_Y=%s SHAPER_FREQ_Y=%g" % (
        results["X"][0], results["X"][1], results["Y"][0], results["Y"][1])])
    say("Resonance check done: X %.1f Hz, Y %.1f Hz (%s), applied for this print only." % (
        results["X"][1], results["Y"][1], results["X"][0]))
    log("quick resonance: %s" % results)


def view_state(snap, job):
    settings = snap["timelapse"]
    return {
        "kind": "state",
        "blocked": blocked_reason(snap),
        "printing": is_printing(snap),
        "queue_uploads": snap["queue_uploads"],
        "mesh_ok": snap["mesh_ok"],
        "purge_ok": snap["purge_ok"],
        "adaptive_mesh": snap["adaptive_mesh"],
        "state": snap["state"],
        "afc": snap["afc"],
        "bypass": snap["bypass"],
        "share": snap["share"],
        "lanes": snap["lanes"],
        "mapping": current_mapping(snap, job["tools"]),
        "options": [{"id": switch, "label": label, "on": snap["switches"][switch]}
                    for switch, _, label in OPTIONS if switch in snap["switches"]],
        "timelapse": None if settings is None else {
            "on": bool(job["has_frames"] and settings.get("enabled")),
            "enabled": bool(settings.get("enabled")),
            "mode": settings.get("mode") or "",
        },
    }


# --- the window

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><style>
:root{--fg:#1c2330;--bg:#f3f4f7;--dim:#667085;--acc:#1f8f7e;--accfg:#fff;--bad:#c23a3a;--warn:#a85f00;--line:rgba(127,127,127,.26);--card:rgba(127,127,127,.09);--blk:#3a4352;--brass:#c9a24a}
@media (prefers-color-scheme:dark){:root{--fg:#e8ebf0;--bg:#1b1f26;--dim:#9aa3b2;--acc:#38b9a4;--accfg:#04201a;--bad:#ff8080;--warn:#f0b34a;--blk:#566073}}
*{box-sizing:border-box}
body{margin:0;background:var(--orca-bg,var(--bg));color:var(--orca-fg,var(--fg));font:14px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{padding:16px 18px 92px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px}
.dim{color:var(--dim);font-size:12px}
.hero{position:relative;overflow:hidden;display:flex;flex-wrap:wrap;gap:14px;align-items:center;padding-top:18px}
.hero:before{content:"";position:absolute;left:0;right:0;top:0;height:4px;background:linear-gradient(90deg,#e5484d 0 25%,#f5a524 25% 50%,#2fb6a8 50% 75%,#8896ab 75%)}
#thumbbox{width:84px;height:84px;flex:none;border-radius:12px;background:rgba(127,127,127,.14);display:flex;align-items:center;justify-content:center;overflow:hidden}
#thumbbox img{width:100%;height:100%;object-fit:contain}#thumbbox svg{width:38px;height:38px;color:var(--dim)}
.info{flex:1;min-width:220px}h1{font-size:18px;line-height:1.25;margin:0 0 8px;overflow-wrap:anywhere}
.chips{display:flex;flex-wrap:wrap;gap:6px}.chip{display:inline-flex;align-items:center;gap:6px;padding:2px 10px;border-radius:99px;background:rgba(127,127,127,.14);font-size:12px}
.chip.st:before{content:"";width:7px;height:7px;border-radius:50%;background:#8896ab}.chip.st.ok:before{background:#2fb67a}.chip.st.busy:before{background:#f5a524}
.rig{text-align:right;font-size:12px;color:var(--dim);display:flex;flex-direction:column;align-items:flex-end;gap:5px}.rig b{color:var(--fg);font-size:13px;font-weight:600}
h2{font-size:11px;letter-spacing:.09em;text-transform:uppercase;color:var(--dim);margin:20px 4px 8px;font-weight:600}
.sp{position:relative;display:inline-block;flex:none;width:24px;height:24px;border-radius:50%;background:var(--c,#8896ab);border:1px solid rgba(127,127,127,.7)}
.sp:after{content:"";position:absolute;top:7px;left:7px;right:7px;bottom:7px;border-radius:50%;background:var(--orca-bg,var(--bg));border:1px solid rgba(127,127,127,.55)}
.sp.empty{background:transparent;border:2px dashed rgba(127,127,127,.55)}.sp.empty:after{display:none}
#map{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.fil{padding:12px 12px 12px}.fh{display:flex;align-items:center;gap:9px;margin-bottom:8px}
.ft{font-weight:600}.fmeta{flex:1;min-width:0}.fto{font-size:12px;color:var(--acc);font-weight:600;white-space:nowrap}
.stage{--f:#8896ab;display:flex;align-items:center;justify-content:center;gap:18px;padding:8px 10px;border-radius:11px;background:rgba(127,127,127,.1);margin-bottom:10px}
.art{width:84px;flex:none}.art svg{display:block;width:100%;height:auto;overflow:visible}
.stage .flow,.stage .drip{fill:var(--f);stroke:rgba(127,127,127,.55);stroke-width:1}.stage .flow{stroke:none}
.stage.none .flow,.stage.none .drip{display:none}
.read{min-width:84px}.read .k{font-size:10px;letter-spacing:.1em;text-transform:uppercase;color:var(--dim);font-weight:600}
.read .temp{font-size:28px;font-weight:700;line-height:1.1}.read .on{margin-top:4px}
.lanes{display:grid;grid-template-columns:repeat(auto-fit,minmax(54px,1fr));gap:6px}
.lane{display:flex;flex-direction:column;align-items:center;gap:4px;padding:7px 4px;text-align:center;border-radius:10px;border:1.5px solid var(--line);background:transparent;color:inherit;font:inherit;cursor:pointer}
.lane:hover:not(:disabled){border-color:var(--acc)}.lane.on{border-color:var(--acc);background:rgba(56,185,164,.14);box-shadow:0 0 0 1px var(--acc) inset}
.lane:disabled{cursor:default;opacity:.55}.lane .ln{font-weight:600;font-size:12px;line-height:1.2}.lane .dim{font-size:11px;line-height:1.1}
.mapbar{display:flex;justify-content:center;margin-top:12px}
#options{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.opt{position:relative;display:flex;flex-wrap:wrap;align-items:flex-start;gap:6px 10px;padding:12px 14px;cursor:pointer}
.opt .ic{order:1;width:22px;height:22px;color:var(--acc);flex:none}.opt .tt{order:2;flex:1;min-width:0}.opt input[type=checkbox]{order:3}
.opt .tx{font-weight:600}.opt .more{flex-basis:100%;order:4;display:flex;align-items:center;gap:6px;padding-left:32px}
.opt input[type=checkbox]{-webkit-appearance:none;appearance:none;position:relative;flex:none;width:38px;height:22px;margin:0;border-radius:11px;background:rgba(127,127,127,.42);cursor:pointer;transition:background .15s}
.opt input[type=checkbox]:after{content:"";position:absolute;top:2px;left:2px;width:18px;height:18px;border-radius:50%;background:#fff;box-shadow:0 1px 2px rgba(0,0,0,.35);transition:transform .15s}
.opt input[type=checkbox]:checked{background:var(--acc)}.opt input[type=checkbox]:checked:after{transform:translateX(16px)}
.opt.off{opacity:.55;cursor:default}.opt.off input{cursor:default}
.opt input[type=number]{width:74px;padding:3px 6px;border-radius:7px;border:1px solid var(--line);background:transparent;color:inherit;font:inherit}
#message div{margin-top:10px;padding:9px 12px;border-radius:10px;border-left:4px solid;font-size:13px}
#message .bad{background:rgba(220,60,60,.12);border-color:var(--bad);color:var(--bad)}#message .warn{background:rgba(240,170,40,.13);border-color:var(--warn);color:var(--warn)}
#message .prog{background:var(--card);border-color:var(--acc);color:var(--fg)}
#ver{margin:14px 4px 0;font-size:11px;overflow-wrap:anywhere}
.foot{position:fixed;left:0;right:0;bottom:0;display:flex;flex-wrap:wrap;gap:8px;padding:12px 18px;background:var(--orca-bg,var(--bg));border-top:1px solid var(--line)}.foot .gap{flex:1}
button.btn{padding:7px 14px;border-radius:9px;border:1px solid var(--line);background:var(--card);color:inherit;font:inherit;cursor:pointer}
button.btn:hover:not(:disabled){border-color:var(--acc)}button.btn.ghost{background:transparent}
button.btn.main{background:var(--acc);color:var(--accfg);border-color:var(--acc);font-weight:600;padding:7px 18px}
button.btn:disabled{opacity:.45;cursor:default}
</style></head><body><div class="wrap">
<div class="card hero"><div id="thumbbox"><img id="thumb" hidden alt=""><svg id="thumbph" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h5c4 0 4 6 8 6M3 10h5c3 0 3-2 5-2M3 14h5c3 0 3 2 5 2M3 18h5c4 0 4-6 8-6"/><path d="M16 12h5M18.5 9.5 21 12l-2.5 2.5"/></svg></div>
<div class="info"><h1 id="name"></h1><div id="facts" class="chips"></div></div>
<div class="rig"><b id="rigname"></b><span class="chip st" id="status">Reading the printer...</span></div></div>
<div id="mapbox" hidden><h2>Filament to lane</h2><div id="map"></div><div class="mapbar"><button class="btn" id="auto">Auto match colours</button></div></div>
<h2>This print only</h2>
<div id="options">
<label class="card opt" id="shaperrow"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12h3l2.5-7 4 14 3-10 2 3h5.5"/></svg><input type="checkbox" id="quick_shaper"><span class="tt"><span class="tx">Quick resonance check</span><br><span class="dim">About a minute. This print only, nothing is saved.</span></span></label>
<label class="card opt" id="meshrow"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M3 15h18M9 3v18M15 3v18"/></svg><input type="checkbox" id="bed_mesh"><span class="tt"><span class="tx">Level the bed first</span><br><span class="dim">New bed mesh, adds a few minutes. <span id="meshnote"></span></span></span></label>
<label class="card opt" id="purgerow"><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3s6 6.5 6 11a6 6 0 0 1-12 0c0-4.5 6-11 6-11z"/></svg><input type="checkbox" id="purge"><span class="tt"><span class="tx">Purge old filament</span><br><span class="dim">Clears the nozzle into the waste tray. <span id="purgenote"></span></span></span><span class="more"><input type="number" id="purge_length" min="1" max="1000" step="1" placeholder="default"> <span class="dim">mm</span></span></label>
<label class="card opt" id="tl" hidden><svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="13" r="8"/><path d="M12 9v4l3 2M9 2h6"/></svg><input type="checkbox" id="timelapse"><span class="tt"><span class="tx">Timelapse</span><br><span class="dim">A frame at every layer. <span id="tlnote"></span></span></span></label>
</div>
<div id="message"></div>
<div class="dim" id="ver"></div></div>
<div class="foot"><button class="btn ghost" id="refresh">Refresh</button><span class="gap"></span>
<button class="btn ghost" id="cancel">Cancel send</button><button class="btn" id="skip">Send unchanged</button><button id="apply" class="btn main" disabled>Apply &amp; send</button></div>
<script>
const job=__JOB__;const $=id=>document.getElementById(id);let view=null,mapping={},busy=false;
const send=m=>window.orca.postMessage(m);
const text=(tag,value,cls)=>{const e=document.createElement(tag);e.textContent=value;if(cls)e.className=cls;return e};
const hex=c=>/^#?[0-9a-f]{3,8}$/i.test(c||'')?(c[0]=='#'?c:'#'+c):'';
const spool=(c,empty)=>{const s=document.createElement('span');s.className='sp'+(empty?' empty':'');if(hex(c))s.style.setProperty('--c',hex(c));return s};
const laneName=n=>{const m=/_(\d+)$/.exec(n||'');return m?'Lane '+m[1]:(n||'')};
// The nozzle drawing is static markup. Its filament and drip take the colour of the chosen lane.
const HOT='<svg viewBox="0 0 84 118" aria-hidden="true"><rect class="flow" x="39" y="0" width="6" height="86" rx="3"/>'+
 '<g fill="rgba(127,127,127,.5)"><rect x="24" y="16" width="36" height="4" rx="2"/><rect x="24" y="24" width="36" height="4" rx="2"/><rect x="24" y="32" width="36" height="4" rx="2"/><rect x="24" y="40" width="36" height="4" rx="2"/></g>'+
 '<rect x="36" y="14" width="12" height="34" rx="2" fill="none" stroke="rgba(127,127,127,.6)" stroke-width="1.5"/>'+
 '<rect x="20" y="50" width="44" height="26" rx="7" fill="var(--blk)" stroke="rgba(127,127,127,.5)"/><circle cx="31" cy="63" r="3.2" fill="#f08a24"/><circle cx="53" cy="63" r="3.2" fill="#38b9a4"/>'+
 '<path d="M29 76h26l-7 15H36z" fill="var(--brass)" stroke="rgba(0,0,0,.25)"/><rect x="39" y="91" width="6" height="4" fill="var(--brass)"/>'+
 '<path class="drip" d="M42 98c3 4 5 6.5 5 9a5 5 0 0 1-10 0c0-2.500 2-5 5-9z"/></svg>';
$('name').textContent=job.name;$('ver').textContent='Plugin '+job.plugin;$('rigname').textContent=job.printer||'';
for(const part of [job.time,job.grams?job.grams.toFixed(0)+' g':'',job.layers?job.layers+' layers':'',job.changes?job.changes+' filament changes':'',job.bed?'Bed '+Math.round(job.bed)+'\u00b0':''].filter(Boolean))$('facts').append(text('span',part,'chip'));
if(job.thumbnail){$('thumb').src='data:image/png;base64,'+job.thumbnail;$('thumb').hidden=false;$('thumbph').style.display='none'}
function problems(){const out=[];if(!view)return ['-'];if(view.blocked)out.push(view.blocked);
 if(view.afc&&!view.bypass){const seen={};for(const t of job.tools){const n=mapping[t.tool],l=view.lanes.find(x=>x.name==n);
  if(!l)out.push('T'+t.tool+' has no lane.');else if(!l.filled)out.push('T'+t.tool+': '+n+' has no filament.');
  else if(seen[n]&&!view.share)out.push(n+' is used twice.');seen[n]=1}}return out}
function warnings(){const out=[];if(!view||!view.afc||view.bypass)return out;for(const t of job.tools){const l=view.lanes.find(x=>x.name==mapping[t.tool]);
 if(l&&l.material&&t.material&&l.material.replace(/\W/g,'').toUpperCase()!=t.material.replace(/\W/g,'').toUpperCase())out.push('T'+t.tool+' was sliced for '+t.material+', '+l.name+' has '+l.material+'.')}return out}
function drawMap(){const box=$('map');box.textContent='';for(const t of job.tools){
 const card=document.createElement('div'),head=document.createElement('div'),meta=document.createElement('div'),stage=document.createElement('div'),art=document.createElement('div'),read=document.createElement('div'),row=document.createElement('div');
 const cur=view.lanes.find(x=>x.name==mapping[t.tool]),shown=cur&&cur.filled?(hex(cur.colour)||'#8896ab'):'';
 card.className='card fil';head.className='fh';meta.className='fmeta';row.className='lanes';stage.className='stage'+(shown?'':' none');read.className='read';art.className='art';
 if(shown)stage.style.setProperty('--f',shown);art.innerHTML=HOT;
 meta.append(text('div','T'+t.tool+' \u00b7 '+(t.material||'unknown'),'ft'),text('div',t.grams?t.grams.toFixed(1)+' g':'','dim'));
 head.append(spool(t.colour),meta,text('div',mapping[t.tool]?'\u2192 '+laneName(mapping[t.tool]):'choose a lane','fto'));
 read.append(text('div','Nozzle','k'),text('div',t.nozzle?Math.round(t.nozzle)+'\u00b0':'\u2013','temp'),text('div',cur&&cur.filled?laneName(cur.name)+(cur.material?' \u00b7 '+cur.material:''):'no lane','dim on'));
 stage.append(art,read);
 for(const l of view.lanes){const b=document.createElement('button'),on=mapping[t.tool]==l.name;
  b.type='button';b.className='lane'+(on?' on':'');b.disabled=busy||!l.filled;b.setAttribute('aria-pressed',on?'true':'false');b.dataset.lane=l.name;b.title=l.name+(l.extruder?' ('+l.extruder+')':'');
  b.append(spool(l.colour,!l.filled),text('div',laneName(l.name),'ln'),text('div',l.filled?(l.material||'unset'):'empty','dim'));
  b.onclick=()=>choose(t.tool,l.name);row.append(b)}
 card.append(head,stage,row);box.append(card)}}
function choose(tool,lane){if(!view.share)for(const k in mapping)if(k!=tool&&mapping[k]==lane)mapping[k]=mapping[tool];mapping[tool]=lane;draw()}
function draw(){if(!view)return;$('mapbox').hidden=!view.afc||view.bypass||!job.tools.length;if(!$('mapbox').hidden)drawMap();
 const bad=problems(),warn=warnings(),m=$('message');m.textContent='';if(bad.length)m.append(text('div',bad.join(' '),'bad'));if(warn.length)m.append(text('div',warn.join(' '),'warn'));
 if(view.printing)m.append(text('div',view.queue_uploads?'The printer is printing. With Upload and Print, Moonraker adds this file to its print queue.':'The printer is printing, and Moonraker has queue_gcode_uploads off, so this file will be stored but not queued or printed.','warn'));
 $('apply').disabled=busy||bad.length>0;for(const id of ['refresh','auto','cancel','skip'])$(id).disabled=busy}
function dim(id,off){$(id).classList.toggle('off',!!off)}
function load(state){view=state;mapping=Object.assign({},state.mapping);
 const st=$('status');st.hidden=false;st.textContent='Printer '+(state.state||'unknown');st.className='chip st '+(['standby','complete','ready','cancelled'].includes(state.state)?'ok':['printing','paused'].includes(state.state)?'busy':'');
 for(const o of state.options){const l=document.createElement('label'),i=document.createElement('input');l.className='card opt';i.type='checkbox';i.dataset.option=o.id;i.checked=o.on;l.append(i,text('span',o.label,'tx'));$('options').append(l)}
 const bm=$('bed_mesh');bm.disabled=!state.mesh_ok||state.adaptive_mesh;if(bm.disabled)bm.checked=false;dim('meshrow',bm.disabled);$('meshnote').textContent=!state.mesh_ok?'(not on this printer)':state.adaptive_mesh?'(COSMOS already makes a mesh every print)':'';
 const pg=$('purge');pg.disabled=!state.purge_ok;if(pg.disabled){pg.checked=false;$('purge_length').disabled=true}dim('purgerow',pg.disabled);$('purgenote').textContent=state.purge_ok?'':'(not on this printer)';
 $('purge_length').placeholder='default';
 const t=state.timelapse;$('tl').hidden=!t;if(t){$('timelapse').checked=t.on;
  $('tlnote').textContent=!t.enabled||t.mode!='layermacro'?'(turning this on also enables layer timelapse on the printer)':''}
 draw()}
function options(){const out={quick_shaper:$('quick_shaper').checked,bed_mesh:$('bed_mesh').checked&&!$('bed_mesh').disabled,purge:$('purge').checked&&!$('purge').disabled,purge_length:$('purge_length').value};document.querySelectorAll('[data-option]').forEach(i=>out[i.dataset.option]=i.checked);
 return out}
window.orca.onMessage(d=>{if(d.kind=='progress'){$('message').textContent='';$('message').append(text('div',d.message,'prog'));return}busy=false;if(d.kind=='state')load(d);else if(d.kind=='mapping'){mapping=d.mapping;draw()}
 else if(d.kind=='error'){if(!view){$('status').hidden=true}$('message').textContent='';$('message').append(text('div',d.message,'bad'));$('apply').disabled=!view;for(const id of ['refresh','auto','cancel','skip'])$(id).disabled=false}});
$('refresh').onclick=()=>{busy=true;draw();send({action:'read'})};$('auto').onclick=()=>{send({action:'auto'})};
$('cancel').onclick=()=>send({action:'cancel'});$('skip').onclick=()=>send({action:'skip'});
$('apply').onclick=()=>{busy=true;draw();send({action:'apply',mapping,options:options(),timelapse:view.timelapse?$('timelapse').checked:null})};
send({action:'read'});
</script></body></html>"""


def page_html(job):
    return PAGE.replace("__JOB__", json.dumps(job).replace("<", "\\u003c"))


NO_ADDRESS_NOTE = ("The setup window opens when you send a print to the printer, and this profile has no printer address, "
                   "so the G-code was only exported. To use it: open the printer settings, enter the Centauri's IP address as "
                   "the print host, then slice and click Send Print.")
_no_address_noted = False

USE_3MF_NOTE = ("This print is being sent unchanged, without the setup window, because the printer "
                "profile has \"Use 3MF instead of G-code\" on.\n\nTurn it off under Printer settings > "
                "Basic information, save the profile, then slice and send again.")


def is_3mf_send(path, output_name):
    """With Use 3MF on, Orca reports a send as a File export, but its target is a temp
    bundle beside the working G-code. A real export goes where the user chose."""
    if not output_name or not str(output_name).lower().endswith(".3mf"):
        return False
    return os.path.normcase(os.path.dirname(os.path.abspath(path))) == \
        os.path.normcase(os.path.dirname(os.path.abspath(str(output_name))))


def is_centauri(config_value):
    identity = "%s %s" % (config_value("printer_model") or "", config_value("printer_settings_id") or "")
    return re.search(r"centauri", identity, re.I) is not None


def printer_address(config_value):
    address = str(config_value("print_host") or "").strip().strip('"')
    port = str(config_value("printhost_port") or "").strip().strip('"')
    if address and port:
        parts = urllib.parse.urlsplit(address if "://" in address else "http://" + address)
        if parts.port is None:
            address = urllib.parse.urlunsplit((parts.scheme, parts.netloc + ":" + port, parts.path, parts.query, parts.fragment))
    return address


class SetupSession:
    """One window: its messages arrive on the UI thread, so printer calls get a thread."""

    def __init__(self, client, job, path):
        self.client = client
        self.job = job
        self.path = path
        self.window = None
        self.done = threading.Event()
        self.result = "cancel"
        self.working = threading.Lock()
        self.last_snapshot = None
        self.ready = threading.Event()  # the page has loaded and asked for the printer

    def post(self, payload):
        if self.window is not None and not self.done.is_set():
            self.window.post(payload)

    def finish(self, result):
        self.result = result
        self.done.set()

    def on_message(self, message):
        action = message.get("action") if isinstance(message, dict) else None
        log("window message: %s" % action)
        if action == "read":
            self.ready.set()
        if action == "cancel":
            self.finish("cancel")
        elif action == "skip":
            self.finish("continue")
        elif action == "auto":
            if self.last_snapshot:
                self.post({"kind": "mapping", "mapping": auto_mapping(self.last_snapshot, self.job["tools"])})
        elif action in ("read", "apply"):
            threading.Thread(target=self._work, args=(message,), daemon=True).start()

    def _work(self, message):
        if not self.working.acquire(blocking=False):
            return
        try:
            if message["action"] == "read":
                self.last_snapshot = self.client.snapshot()
                self.post(view_state(self.last_snapshot, self.job))
            else:
                apply_setup(self.client, self.job, self.path, message,
                            lambda text: self.post({"kind": "progress", "message": text}))
                self.finish("continue")
        except (SetupError, OSError, ValueError, KeyError, TypeError) as error:
            self.post({"kind": "error", "message": str(error)})
        finally:
            self.working.release()


if orca is not None:
    class CentauriCosmosSend(orca.slicing.SlicingPipelineCapabilityBase):
        def get_name(self):
            return "Centauri COSMOS Send"

        def on_load(self):
            log("loaded %s from %s" % (VERSION, os.path.abspath(__file__)))

        def execute(self, ctx):
            if ctx.step != orca.slicing.Step.psGCodePostProcess:
                return orca.ExecutionResult.skipped()
            get = ctx.config_value
            path = os.fspath(ctx.gcode_path) if ctx.gcode_path else ""
            address = printer_address(get)
            log("post-process: host=%r model=%r settings=%r address=%r file=%r" % (
                ctx.host, get("printer_model"), get("printer_settings_id"), address, path))
            if not is_centauri(get):
                return orca.ExecutionResult.skipped("Not a Centauri profile.")
            if str(ctx.host or "File").strip().lower() == "file":
                global _no_address_noted
                if not address and not _no_address_noted and not is_3mf_send(path, ctx.output_name):
                    # Said once per session, so a profile with no address doesn't just look like a plugin that does nothing
                    _no_address_noted = True
                    orca.host.ui.message(NO_ADDRESS_NOTE, "Centauri COSMOS Send")
                if is_3mf_send(path, ctx.output_name):
                    # Orca runs this send on the UI thread, where waiting for a window hangs it
                    orca.host.ui.message(USE_3MF_NOTE, "Centauri COSMOS Send")
                return orca.ExecutionResult.skipped("File export: no printer.")
            if not path or not os.path.isfile(path) or not address:
                return orca.ExecutionResult.skipped("No working file or printer address.")
            try:
                log("reading job")
                job = read_job(path, ctx.output_name or "")
                job["plugin"] = "%s - %s" % (VERSION, os.path.abspath(__file__))
                job["printer"] = str(get("printer_settings_id") or "").strip()
                log("job read: %d tool(s), plugin %s" % (len(job["tools"]), job["plugin"]))
                session = SetupSession(Moonraker(address, str(get("printhost_apikey") or "")), job, path)
                session.window = orca.host.ui.create_window(
                    html=page_html(job), title="Centauri COSMOS Send " + VERSION, width=700, height=820,
                    on_message=session.on_message, on_close=lambda: session.finish(session.result),
                    style=orca.host.ui.WINDOW_MODAL)
            except Exception as error:  # a setup problem must not stop an ordinary send
                log(traceback.format_exc())
                try:
                    orca.host.ui.message("Setup couldn't open, so this print is being sent unchanged.\n\n%s" % error,
                                         "Centauri COSMOS Send")
                except Exception:
                    log(traceback.format_exc())
                return orca.ExecutionResult.success("Setup unavailable (%s). Sending unchanged." % error)
            log("window open")
            started = time.monotonic()
            try:
                while not session.done.wait(0.15):
                    if ctx.cancelled():
                        session.finish("cancel")
                    waited = time.monotonic() - started
                    # A window that never loads, or is left unanswered, would hold Orca's send job forever.
                    if not session.ready.is_set() and waited > WINDOW_LOAD_SECONDS:
                        log("window never loaded after %d s" % waited)
                        session.finish("cancel")
                        orca.host.ui.message("The setup window didn't load, so the send was cancelled. Nothing was changed.", "Centauri COSMOS Send")
                    elif waited > WINDOW_IDLE_SECONDS:
                        log("window left open for %d s" % waited)
                        session.finish("cancel")
            finally:
                if session.window.is_open():
                    session.window.close()
                with session.working:  # a file edit in progress finishes first
                    pass
            log("window closed: " + session.result)
            if session.result == "cancel":
                return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, "Send cancelled.")
            return orca.ExecutionResult.success("Print setup done.")

    @orca.plugin
    class CentauriCosmosSendPlugin(orca.base):
        def register_capabilities(self):
            orca.register_capability(CentauriCosmosSend)
