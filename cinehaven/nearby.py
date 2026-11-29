"""Which TV is closest to this computer?

Smart TVs (Samsung etc.) also send out Bluetooth signals with their name. The stronger the signal
(RSSI, in dBm – closer to 0 is stronger), the closer the TV. We listen for a few seconds through
BlueZ (the system's Bluetooth service, over D-Bus – nothing to install) and match the Bluetooth
names to the TVs found on the network. If Bluetooth is off or the TV isn't heard, the TV picked
last time counts as the closest.
"""
import re
import threading
import time

from .health import log

BLUEZ = "org.bluez"


def _norm(name):
    """'[TV] Samsung 7 Series (65)' and 'Samsung 7 Series (65)' -> 'samsung 7 series 65'"""
    n = re.sub(r"^\[tv\]\s*", "", (name or "").strip().lower())
    return re.sub(r"[^a-z0-9]+", " ", n).strip()


def bluetooth_rssi(seconds=6.0):
    """{normalised name: strongest RSSI heard} for devices nearby (empty if Bluetooth is unavailable)."""
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except Exception:
        return {}
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        objs = bus.call_sync(BLUEZ, "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects", None,
                             GLib.VariantType("(a{oa{sa{sv}}})"), 0, 5000, None).unpack()[0]
    except Exception as e:
        log.info("Nearby: no Bluetooth (%s)", e)
        return {}
    adapter = next((p for p, ifs in objs.items() if "org.bluez.Adapter1" in ifs), None)
    if not adapter or not objs[adapter]["org.bluez.Adapter1"].get("Powered"):
        return {}
    names, rssi = {}, {}
    lock = threading.Lock()

    def note(path, props):
        with lock:
            if "Name" in props or "Alias" in props:
                names[path] = props.get("Name") or props.get("Alias")
            if "RSSI" in props:
                rssi[path] = max(rssi.get(path, -999), int(props["RSSI"]))

    for p, ifs in objs.items():
        if "org.bluez.Device1" in ifs:
            d = ifs["org.bluez.Device1"]
            names[p] = d.get("Name") or d.get("Alias")   # old RSSI values are stale: only count fresh ones

    def on_signal(_c, _s, path, iface, sig, params, _d):
        try:
            if sig == "PropertiesChanged":
                i, changed, _inv = params.unpack()
                if i == "org.bluez.Device1":
                    note(path, changed)
            elif sig == "InterfacesAdded":
                p, ifs = params.unpack()
                if "org.bluez.Device1" in ifs:
                    note(p, ifs["org.bluez.Device1"])
        except Exception:
            pass

    ctx = GLib.MainContext.new()
    ctx.push_thread_default()
    subs = [bus.signal_subscribe(BLUEZ, "org.freedesktop.DBus.Properties", "PropertiesChanged", None, None,
                                 Gio.DBusSignalFlags.NONE, on_signal, None),
            bus.signal_subscribe(BLUEZ, "org.freedesktop.DBus.ObjectManager", "InterfacesAdded", None, None,
                                 Gio.DBusSignalFlags.NONE, on_signal, None)]
    started = False
    try:
        try:
            bus.call_sync(BLUEZ, adapter, "org.bluez.Adapter1", "StartDiscovery", None, None, 0, 5000, None)
            started = True
        except Exception as e:
            log.info("Nearby: Bluetooth scan not possible (%s)", e)
        end = time.time() + seconds
        while time.time() < end:
            ctx.iteration(False)
            time.sleep(0.05)
    finally:
        if started:
            try:
                bus.call_sync(BLUEZ, adapter, "org.bluez.Adapter1", "StopDiscovery", None, None, 0, 3000, None)
            except Exception:
                pass
        for s in subs:
            bus.signal_unsubscribe(s)
        ctx.pop_thread_default()
    # signals arrive on the thread-default context we pushed; also read the current values once more
    try:
        objs = bus.call_sync(BLUEZ, "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects", None,
                             GLib.VariantType("(a{oa{sa{sv}}})"), 0, 5000, None).unpack()[0]
        for p, ifs in objs.items():
            d = ifs.get("org.bluez.Device1")
            if d and "RSSI" in d and p in rssi:
                rssi[p] = max(rssi[p], int(d["RSSI"]))
            elif d and "RSSI" in d and started:
                rssi[p] = int(d["RSSI"])
    except Exception:
        pass
    out = {}
    for p, r in rssi.items():
        n = _norm(names.get(p))
        if n:
            out[n] = max(out.get(n, -999), r)
    return out


def _tv_label(name):
    """'[TV] Samsung 7 Series (65)' -> 'Samsung 7 Series 65″'"""
    n = re.sub(r"^\[TV\]\s*", "", name or "")
    return re.sub(r"\s*\((\d{2,3})\)\s*$", r" \1″", n).replace("_", " ")


def _host(dev):
    for attr in ("host",):
        if getattr(dev, attr, None):
            return getattr(dev, attr)
    url = getattr(dev, "avt_url", "") or ""
    m = re.match(r"https?://([^:/]+)", url)
    return m.group(1) if m else None


def closest_tv(devs, remembered=None, seconds=6.0, heard=None):
    """-> (device, how) the TV (not Apple TV / AirPlay box) closest to this computer, or (None, None).

    how: "bluetooth" (measured, with signal), "remembered" (picked last time) or "only" (the only TV)."""
    tvs = [d for d in devs if d.kind in ("DLNA", "Chromecast")]
    if not tvs:
        return None, None
    if heard is None:
        heard = bluetooth_rssi(seconds)
    best = None
    for d in tvs:
        n = _norm(d.name)
        r = heard.get(n)
        if r is None:                            # names may differ a little: match on the size, e.g. "65"
            for hn, hr in heard.items():
                if n and (n in hn or hn in n):
                    r = hr
        if r is not None and (best is None or r > best[1]):
            best = (d, r)
    if best:
        log.info("Nearby: closest TV %s (Bluetooth %d dBm)", best[0].name, best[1])
        best[0].rssi = best[1]
        return best[0], "bluetooth"
    if remembered:
        for d in tvs:
            if d.name == remembered or _host(d) == remembered:
                return d, "remembered"
    if len(tvs) == 1:
        return tvs[0], "only"
    return None, None
