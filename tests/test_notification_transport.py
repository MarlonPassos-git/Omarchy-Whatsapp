"""Exercise notification replacement and clicks on a private session bus."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

try:
    from gi.repository import Gio, GLib
except (ImportError, ValueError):
    Gio = GLib = None


ROOT = Path(__file__).resolve().parents[1]
INTERFACE = "org.freedesktop.Notifications"
OBJECT_PATH = "/org/freedesktop/Notifications"
NOTIFICATIONS = """
<node>
  <interface name="org.freedesktop.Notifications">
    <method name="Notify">
      <arg type="s" direction="in"/><arg type="u" direction="in"/>
      <arg type="s" direction="in"/><arg type="s" direction="in"/>
      <arg type="s" direction="in"/><arg type="as" direction="in"/>
      <arg type="a{sv}" direction="in"/><arg type="i" direction="in"/>
      <arg type="u" direction="out"/>
    </method>
    <signal name="ActionInvoked"><arg type="u"/><arg type="s"/></signal>
  </interface>
</node>
"""
NOTIFY_WORKER = """
import json
import sys
from pathlib import Path
import omawhatsapp_core as helper

helper.OMARCHY_SHELL = Path("/usr/bin/true")
print(json.dumps(helper.Backend().notify_open(json.load(sys.stdin))))
"""


@unittest.skipUnless(Gio is not None and shutil.which("dbus-daemon"),
                     "PyGObject and dbus-daemon are needed for the private bus")
class NotificationTransportTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

        bus = Gio.TestDBus.new(Gio.TestDBusFlags.NONE)
        bus.up()
        self.addCleanup(bus.down)
        self.connection = Gio.DBusConnection.new_for_address_sync(
            bus.get_bus_address(), Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
            | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None,
        )
        self.addCleanup(self.connection.close_sync, None)
        self.requests = []
        node = Gio.DBusNodeInfo.new_for_xml(NOTIFICATIONS)
        registration = self.connection.register_object(
            OBJECT_PATH, node.interfaces[0], self.on_notify, None, None,
        )
        self.addCleanup(self.connection.unregister_object, registration)
        self.connection.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "RequestName", GLib.Variant("(su)", (INTERFACE, 0)), None,
            Gio.DBusCallFlags.NONE, 1000, None,
        )
        self.environment = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=bus.get_bus_address(),
                                HOME=str(self.root),
                                XDG_STATE_HOME=str(self.root), XDG_CONFIG_HOME=str(self.root),
                                WACLI_STORE_DIR=str(self.root / "synthetic-store"),
                                PYTHONDONTWRITEBYTECODE="1")
        state = self.root / "omawhatsapp"
        state.mkdir(mode=0o700)
        preferences = state / "preferences.json"
        preferences.write_text(json.dumps({
            "version": 4, "notifications": {"enabled": True, "content": "preview"},
        }), encoding="utf-8")
        preferences.chmod(0o600)

    def on_notify(self, _connection, _sender, _path, _interface, _method, parameters, invocation):
        self.requests.append(parameters.unpack())
        invocation.return_value(GLib.Variant("(u)", (42,)))

    def wait_for(self, predicate):
        loop = GLib.MainLoop()

        def check():
            if predicate():
                loop.quit()
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        poll = GLib.timeout_source_new(10)
        poll.set_callback(lambda *_args: check())
        poll.attach(loop.get_context())
        deadline = GLib.timeout_source_new(5000)
        deadline.set_callback(lambda *_args: loop.quit())
        deadline.attach(loop.get_context())
        try:
            loop.run()
        finally:
            poll.destroy()
            deadline.destroy()
        self.assertTrue(predicate(), "notification worker timed out")

    def worker(self, body):
        process = subprocess.Popen(
            [sys.executable, "-c", NOTIFY_WORKER], cwd=ROOT / "bin", env=self.environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.__exit__, None, None, None)
        self.addCleanup(process.kill)
        with process.stdin:
            json.dump({"target": {"account": "demo", "jid": "synthetic@g.us"},
                       "content": "preview", "summary": "Synthetic group",
                       "body": body}, process.stdin)
        process.stdin = None
        return process

    def test_private_replacement_opens_once_when_the_daemon_broadcasts_the_click(self):
        first = self.worker("Alex: first synthetic message")
        self.wait_for(lambda: len(self.requests) == 1)
        second = self.worker("Alex: second synthetic message")
        self.wait_for(lambda: len(self.requests) == 2)
        original, replacement = self.requests
        self.assertEqual(original[:6], (
            "OmaWhatsApp", 0, "whatsapp", "Synthetic group",
            "Alex: first synthetic message", ["default", "Open chat"],
        ))
        self.assertEqual(replacement[:6], (
            "OmaWhatsApp", 42, "whatsapp", "Synthetic group",
            "Alex: second synthetic message", ["default", "Open chat"],
        ))
        self.assertEqual(replacement[6]["category"], "im.received")
        self.connection.emit_signal(None, OBJECT_PATH, INTERFACE, "ActionInvoked",
                                    GLib.Variant("(us)", (42, "default")))
        for process, opened in ((first, False), (second, True)):
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout), {"ok": True, "kind": "notify-open", "opened": opened})
            self.assertNotIn("synthetic message", stderr)
