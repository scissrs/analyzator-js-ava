#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PenzCity DevBox — панель управления игрой pnz-city.js
=====================================================

Программа-лаунчер и конфигуратор для браузерной игры Penzville (pnz-city.js,
движок OpenFL / Apache Royale, ~62 МБ скомпилированный бандл).

Как это работает (всё исследовано по коду бандла):
  * Игра запускается функцией  new Main(params)  из HTML-страницы,
    где params — объект с flashVars и опциональными config/versions.
  * Canvas монтируется в элемент  <div id="openfl-content">.
  * Все константы поведения лежат в глобальном объекте  penzville.Config
    (FPS, FULLSCREEN, WORLD_SCALE, GLOBAL_SCALE, BASE_DPI и т.д.),
    а "глубокие" настройки читаются из appconfig (production, socialNetwork,
    allowedIds, accountHost, accountPort, locale и др.).
  * Ресурсы (графика, звук, пакеты .abp) подгружаются с CDN во время работы.

PenzCity DevBox:
  1. Генерирует правильную HTML-обёртку (index.html) для игры.
  2. Вводит настройки ДО старта игры: правка penzville.Config на лету +
     прокси-перехват appconfig — файл игры при этом не изменяется.
  3. Поднимает локальный HTTP-сервер (браузеры не запускают canvas-игры
     с file://).
  4. Открывает предпросмотр: встроенное окно (pywebview, если установлен)
     или системный браузер.
  5. Захватывает console.log/error игры в окно «Консоль игры».
  6. Анализирует бандл: версия, движок, соцсети, музыка, константы, URL.
  7. Хранит профили настроек (JSON) и состояние между запусками.

Запуск:            python penzcity_devbox.py
Требуется:         Python 3.8+ с tkinter. pywebview — опционально
                   (кнопка установки есть на вкладке «Дополнительно»).
Файл игры:         pnz-city.js кладётся рядом с программой (или укажите путь).
"""

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

APP_NAME = "PenzCity DevBox"
APP_VERSION = "1.2"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(APP_DIR, "devbox_state.json")
PROFILES_DIR = os.path.join(APP_DIR, "profiles")
WORKSPACE_DIR = os.path.join(APP_DIR, "penzcity_workspace")

# ----------------------------------------------------------------------------
# Палитра (тёмная тема в духе VS Code)
# ----------------------------------------------------------------------------
BG = "#1e1e1e"
PANEL = "#252526"
ENTRY_BG = "#2a2a2b"
ENTRY_BORDER = "#3c3c3c"
FG = "#d4d4d4"
MUTED = "#9a9a9a"
ACCENT = "#0e639c"
ACCENT_HOVER = "#1177bb"
ACCENT_TEXT = "#4fc1ff"
GREEN = "#4ec9b0"
RED = "#f48771"
YELLOW = "#dcdcaa"
ORANGE = "#ce9178"
PURPLE = "#c586c0"

UI_FONT_FAMILY = "Segoe UI"
MONO_FONT_FAMILY = "Consolas"


def _has_cyrillic(root, family):
    """Проверяет, что шрифт реально содержит кириллицу (а не подставляет пустой глиф)."""
    try:
        f = tkfont.Font(root=root, family=family, size=12)
        notdef = f.measure("\uFFFF")
        return f.measure("Я") > 0 and f.measure("Я") != notdef
    except Exception:
        return False


def pick_fonts():
    global UI_FONT_FAMILY, MONO_FONT_FAMILY
    try:
        probe = tk.Tk()
        probe.withdraw()
        fams = set(tkfont.families(probe))
        for f in ("Segoe UI", "Helvetica Neue", "DejaVu Sans", "Arial"):
            if f in fams and _has_cyrillic(probe, f):
                UI_FONT_FAMILY = f
                break
        for f in ("Consolas", "Menlo", "DejaVu Sans Mono", "Liberation Mono", "Courier New"):
            if f in fams and _has_cyrillic(probe, f):
                MONO_FONT_FAMILY = f
                break
        probe.destroy()
    except Exception:
        pass


def ui_font(size=10, bold=False):
    return (UI_FONT_FAMILY, size, "bold" if bold else "normal")


def mono_font(size=10):
    return (MONO_FONT_FAMILY, size)


# ----------------------------------------------------------------------------
# Описание всех управляемых настроек игры.
# Каждая настройка = перезапись свойства penzville.Config.* (группа "config")
# или ключа appconfig (группа "appconfig") на этапе старта игры.
# ----------------------------------------------------------------------------
GAME_SETTINGS = [
    # --- key, group, type, default, extra, метка ---
    ("FPS", "config", "int", 25, 10, 60,
     "Частота кадров игры (FPS)"),
    ("FULLSCREEN", "config", "bool", False, None, None,
     "Полноэкранный режим мира"),
    ("GLOBAL_SCALE", "config", "float", 1.0, 0.5, 2.0,
     "Глобальный масштаб интерфейса"),
    ("WORLD_SCALE", "config", "float", 1.0, 0.5, 4.0,
     "Текущий масштаб мира"),
    ("MIN_WORLD_SCALE", "config", "float", 1.0, 0.5, 4.0,
     "Минимальный масштаб мира (отдаление)"),
    ("MAX_WORLD_SCALE", "config", "float", 4.0, 1.0, 8.0,
     "Максимальный масштаб мира (приближение)"),
    ("MIN_APPLICATION_WIDTH", "config", "int", 760, 320, 1920,
     "Минимальная ширина окна"),
    ("MIN_APPLICATION_HEIGHT", "config", "int", 650, 240, 1200,
     "Минимальная высота окна"),
    ("START_APPLICATION_WIDTH", "config", "int", 760, 320, 1920,
     "Стартовая ширина приложения"),
    ("START_APPLICATION_HEIGHT", "config", "int", 650, 240, 1200,
     "Стартовая высота приложения"),
    ("BASE_SCALE", "config", "float", 1.8, 0.5, 4.0,
     "Базовый масштаб (для мобильных DPR)"),
    ("BASE_DPI", "config", "int", 440, 96, 960,
     "Базовое значение DPI"),
    ("WALL_HEIGHT", "config", "int", 200, 0, 400,
     "Высота стен в интерьерах (px)"),
    ("MOBILE_MOUSE_MOVE_SENSITIVITY", "config", "int", 5, 1, 30,
     "Чувствительность перемещения камеры"),
    # --- appconfig-ключи (перехват через прокси) ---
    ("production", "appconfig", "bool", False, None, None,
     "Режим production (выкл = отладка: debug-мир, ?noCache=)"),
    ("showCursor", "appconfig", "bool", True, None, None,
     "Показывать курсор игры"),
    ("collectStats", "appconfig", "bool", False, None, None,
     "Отправлять статистику на statsUrl"),
    ("locale", "appconfig", "str", "", None, None,
     "Язык игры (ru, en, ...; пусто = как в конфиге)"),
    ("allowedIds", "appconfig", "str", "", None, None,
     "ID игроков с доступом к отладке (через запятую)"),
    ("accountHost", "appconfig", "str", "", None, None,
     "Хост аккаунт-сервера (пусто = из конфига игры)"),
    ("accountPort", "appconfig", "int", 0, 0, 65535,
     "Порт аккаунт-сервера (0 = из конфига игры)"),
]

SOCIAL_NETWORKS = [
    ("local", "Локальный запуск (без соцсети)"),
    ("vkontakte", "VKontakte"),
    ("odnoklassniki", "Одноклассники"),
    ("mailru", "Mail.ru Агент"),
    ("gamesmailru", "Игры Mail.ru"),
    ("facebook", "Facebook"),
    ("fotostrana", "Фотострана"),
    ("dnevnik", "Дневник.ру"),
    ("yandex", "Яндекс.Игры"),
    ("tgc", "Tortuga Club"),
    ("tgcMobile", "Tortuga Club (мобильный)"),
    ("tgcStandalone", "Tortuga Club (standalone)"),
    ("unauthorized", "Без авторизации"),
]

PRESETS = [
    ("По умолчанию", {
        "FPS": 25, "FULLSCREEN": False, "GLOBAL_SCALE": 1.0, "WORLD_SCALE": 1.0,
        "MIN_WORLD_SCALE": 1.0, "MAX_WORLD_SCALE": 4.0,
        "MIN_APPLICATION_WIDTH": 760, "MIN_APPLICATION_HEIGHT": 650,
        "START_APPLICATION_WIDTH": 760, "START_APPLICATION_HEIGHT": 650,
        "BASE_SCALE": 1.8, "BASE_DPI": 440, "WALL_HEIGHT": 200,
        "MOBILE_MOUSE_MOVE_SENSITIVITY": 5,
        "production": False, "showCursor": True, "collectStats": False,
        "locale": "", "allowedIds": "", "accountHost": "", "accountPort": 0,
        "socialNetwork": "local",
    }),
    ("Производительность", {
        "FPS": 60, "FULLSCREEN": False, "GLOBAL_SCALE": 0.9, "WORLD_SCALE": 1.0,
        "MIN_WORLD_SCALE": 0.8, "MAX_WORLD_SCALE": 3.0,
        "MIN_APPLICATION_WIDTH": 760, "MIN_APPLICATION_HEIGHT": 650,
        "START_APPLICATION_WIDTH": 900, "START_APPLICATION_HEIGHT": 650,
        "BASE_SCALE": 1.8, "BASE_DPI": 300, "WALL_HEIGHT": 200,
        "MOBILE_MOUSE_MOVE_SENSITIVITY": 8,
        "production": True, "showCursor": True, "collectStats": False,
        "locale": "", "allowedIds": "", "accountHost": "", "accountPort": 0,
        "socialNetwork": "local",
    }),
    ("Разработка / отладка", {
        "FPS": 25, "FULLSCREEN": False, "GLOBAL_SCALE": 1.0, "WORLD_SCALE": 1.0,
        "MIN_WORLD_SCALE": 0.5, "MAX_WORLD_SCALE": 8.0,
        "MIN_APPLICATION_WIDTH": 760, "MIN_APPLICATION_HEIGHT": 650,
        "START_APPLICATION_WIDTH": 1024, "START_APPLICATION_HEIGHT": 768,
        "BASE_SCALE": 1.8, "BASE_DPI": 440, "WALL_HEIGHT": 200,
        "MOBILE_MOUSE_MOVE_SENSITIVITY": 5,
        "production": False, "showCursor": True, "collectStats": False,
        "locale": "ru", "allowedIds": "", "accountHost": "localhost",
        "accountPort": 8125, "socialNetwork": "local",
    }),
    ("Кино-режим (скриншоты)", {
        "FPS": 30, "FULLSCREEN": True, "GLOBAL_SCALE": 1.0, "WORLD_SCALE": 1.2,
        "MIN_WORLD_SCALE": 0.5, "MAX_WORLD_SCALE": 8.0,
        "MIN_APPLICATION_WIDTH": 1024, "MIN_APPLICATION_HEIGHT": 768,
        "START_APPLICATION_WIDTH": 1280, "START_APPLICATION_HEIGHT": 800,
        "BASE_SCALE": 1.8, "BASE_DPI": 440, "WALL_HEIGHT": 200,
        "MOBILE_MOUSE_MOVE_SENSITIVITY": 3,
        "production": False, "showCursor": False, "collectStats": False,
        "locale": "", "allowedIds": "", "accountHost": "", "accountPort": 0,
        "socialNetwork": "local",
    }),
]

# Ключи appconfig, которые игра реально читает из кода (для анализатора).
KNOWN_APPCONFIG_KEYS = [
    "production", "socialNetwork", "accountHost", "accountPort", "apiVersion",
    "allowedIds", "locale", "resourceFormat", "showCursor", "configPrefix",
    "collectStats", "statsUrl", "loginCallback", "corsProxy", "supportUrl",
    "preloaderConfig", "islandMobilePreloader.url", "startUpDialog",
]

# ----------------------------------------------------------------------------
# HTML-обёртка игры. Токены __OVERRIDES_JSON__ / __PARAMS_JSON__ / __GAME_FILE__
# подставляются при сборке. Порядок скриптов критичен:
#   1) перехват console/error,  2) бандл игры,  3) overrides,  4) new Main().
# ----------------------------------------------------------------------------
INDEX_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  html, body { margin:0; padding:0; height:100%; background:#0d0d0d; overflow:hidden; }
  #openfl-content { position:absolute; inset:0; }
  #openfl-content canvas { display:block; width:100%; height:100%; }
  #devbox-boot {
    position:absolute; inset:0; display:flex; flex-direction:column;
    align-items:center; justify-content:center; gap:14px;
    color:#8fd3ff; background:#0d0d0d; font-family:sans-serif; z-index:9;
  }
  #devbox-boot .spin {
    width:38px; height:38px; border:4px solid #233; border-top-color:#4fc1ff;
    border-radius:50%; animation:devbox-rot 1s linear infinite;
  }
  @keyframes devbox-rot { to { transform: rotate(360deg); } }
  #devbox-boot .err { color:#f48771; white-space:pre-wrap; max-width:80vw; font-size:13px; }
</style>
</head>
<body>
<div id="openfl-content"></div>
<div id="devbox-boot"><div class="spin"></div><div>Загрузка PenzCity…</div></div>
<script>
/* --- PenzCity DevBox: перехват консоли и ошибок для окна «Консоль игры» --- */
window.__devboxLog = window.__devboxLog || [];
(function () {
  var buf = window.__devboxLog;
  function push(level, args) {
    try {
      var parts = [];
      for (var i = 0; i < args.length; i++) {
        var a = args[i];
        try {
          parts.push(typeof a === "object" && a !== null ? JSON.stringify(a) : String(a));
        } catch (e) { parts.push("[непечатаемо]"); }
      }
      buf.push({ t: Date.now(), level: level, msg: parts.join(" ") });
      if (buf.length > 20000) buf.splice(0, buf.length - 20000);
    } catch (e) {}
  }
  ["log", "info", "warn", "error"].forEach(function (m) {
    var orig = console[m].bind(console);
    console[m] = function () {
      push(m === "info" ? "INFO" : m.toUpperCase(), arguments);
      try { orig.apply(console, arguments); } catch (e) {}
    };
  });
  window.addEventListener("error", function (e) {
    push("ERROR", [(e.message || "ошибка") + "  @" + (e.filename || "?") + ":" + (e.lineno || "?")]);
  });
  window.addEventListener("unhandledrejection", function (e) {
    push("ERROR", ["Promise: " + (e.reason && (e.reason.stack || e.reason.message) || e.reason)]);
  });
  push("INFO", ["DevBox: страница загружена, ожидание бандла игры…"]);
})();
</script>
<script src="__GAME_FILE__"></script>
<script>
/* --- PenzCity DevBox: применение настроек до старта игры --- */
(function () {
  var OVR = __OVERRIDES_JSON__;
  function info(m) { try { console.info("[DevBox] " + m); } catch (e) {} }
  var C = window.penzville && window.penzville.Config;
  if (!C) { info("penzville.Config не найден — настройки не применены"); return; }

  /* 1. Статические константы penzville.Config.* */
  var applied = 0;
  var cfg = OVR.config || {};
  for (var k in cfg) {
    if (!Object.prototype.hasOwnProperty.call(cfg, k)) continue;
    try { C[k] = cfg[k]; applied++; } catch (e) { info("Не удалось задать " + k + ": " + e); }
  }
  info("penzville.Config: применено переопределений — " + applied);

  /* 2. Социальная сеть */
  if (OVR.socialNetwork) {
    var sn = window.adept && adept.social && adept.social.SocialNetworks
      ? adept.social.SocialNetworks[OVR.socialNetwork] : undefined;
    if (sn === undefined) { C.socialNetwork = OVR.socialNetwork; }
    else { C.socialNetwork = sn; }
    info("socialNetwork = " + OVR.socialNetwork);
  }

  /* 3. Прокси appconfig: перехват чтения ключей конфигурации */
  var AC = OVR.appconfig || {};
  var acKeys = Object.keys(AC);
  if (acKeys.length) {
    var current = ("appconfig" in C) ? C.appconfig : undefined;
    function wrap(orig) {
      var f = {};
      ["getBoolean", "getString", "getInt"].forEach(function (m) {
        f[m] = function (k, d) {
          if (Object.prototype.hasOwnProperty.call(AC, k)) {
            var v = AC[k];
            if (m === "getBoolean") {
              return (v === true || v === 1 || v === "1" || v === "true" || v === "yes");
            }
            if (m === "getInt") { var n = parseInt(v, 10); return isNaN(n) ? (d | 0) : (n | 0); }
            return String(v);
          }
          return orig ? orig[m].call(orig, k, d) : d;
        };
      });
      f.hasKey = function (k) {
        return Object.prototype.hasOwnProperty.call(AC, k) || (orig ? orig.hasKey.call(orig, k) : false);
      };
      f.getList = function (k) { return orig ? orig.getList.call(orig, k) : []; };
      f.getConfiguration = function (k) { return orig ? orig.getConfiguration.call(orig, k) : null; };
      return f;
    }
    try {
      Object.defineProperty(C, "appconfig", {
        configurable: true,
        get: function () { return current; },
        set: function (v) {
          current = wrap(v);
          info("appconfig перехвачен, активных переопределений — " + acKeys.length +
               (v ? "" : " (пока без оригинала)"));
        }
      });
      if (current) { C.appconfig = current; }
      info("Прокси appconfig установлен на ключи: " + acKeys.join(", "));
    } catch (e) { info("Прокси appconfig не установлен: " + e); }
  }

  /* 4. FPS реального Stage (Stage.frameRate жёстко задан в бандле = 25) */
  var fps = cfg.FPS;
  if (fps) {
    var trySet = function () {
      try {
        var st = null;
        if (window.adept && adept.app && adept.app.StageAccess) {
          try { st = adept.app.StageAccess.getStage(); } catch (e) {}
        }
        if (!st && window.openfl && openfl.Lib && openfl.Lib.current) {
          st = openfl.Lib.current.stage;
        }
        if (st && st.frameRate !== undefined && st.frameRate !== fps) {
          st.frameRate = fps;
          info("Stage.frameRate = " + fps);
          return true;
        }
      } catch (e) {}
      return false;
    };
    [200, 700, 1500, 3000, 6000].forEach(function (d) { setTimeout(trySet, d); });
  }
})();
</script>
<script>
/* --- PenzCity DevBox: запуск игры --- */
(function () {
  var boot = document.getElementById("devbox-boot");
  function fail(m) {
    if (boot) boot.innerHTML = '<div class="err">Ошибка запуска игры:\n' + m +
      "\n\nСмотрите вкладку «Консоль игры» в PenzCity DevBox.</div>";
    try { console.error("[DevBox] " + m); } catch (e) {}
  }
  window.addEventListener("DOMContentLoaded", function () {});
  try {
    var params = __PARAMS_JSON__;
    console.info("[DevBox] Вызов new Main(...) с параметрами: " + JSON.stringify(Object.keys(params)));
    new Main(params);
    console.info("[DevBox] Конструктор Main выполнен, игра инициализируется…");
    setTimeout(function () { if (boot && boot.parentNode) boot.parentNode.removeChild(boot); }, 1200);
  } catch (e) {
    fail(e && (e.stack || e.message) || String(e));
  }
})();
</script>
</body>
</html>
"""


# ----------------------------------------------------------------------------
# Утилиты
# ----------------------------------------------------------------------------
def sha256_of(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def human_size(n):
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return "%.1f %s" % (n, unit) if unit != "Б" else "%d %s" % (n, unit)
        n /= 1024.0
    return str(n)


def find_default_game_file():
    candidates = [
        os.path.join(APP_DIR, "pnz-city.js"),
        os.path.join(APP_DIR, "pnz-city.7z"),
        "/home/z/my-project/upload/pnz-city.js",
        os.path.join(os.path.expanduser("~"), "Downloads", "pnz-city.js"),
        os.path.join(os.path.expanduser("~"), "Downloads", "pnz-city.zip"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return ""


def ts_now():
    return time.strftime("%H:%M:%S")


# ----------------------------------------------------------------------------
# Локальный HTTP-сервер игры
# ----------------------------------------------------------------------------
class GameServer:
    """Потокобезопасный статический сервер с журналом запросов."""

    def __init__(self, log_queue):
        self.log_queue = log_queue
        self.server = None
        self.thread = None
        self.port = 0
        self.directory = ""

    def _make_handler(self):
        outer = self

        class Handler(SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=outer.directory, **kw)

            def log_message(self, fmt, *args):
                outer.log_queue.put(("server", "%s  %s" % (ts_now(), fmt % args)))

            def handle_one_request(self):
                try:
                    super().handle_one_request()
                except (ConnectionResetError, BrokenPipeError):
                    self.close_connection = True

            def copyfile(self, source, outputfile):
                try:
                    super().copyfile(source, outputfile)
                except (ConnectionResetError, BrokenPipeError):
                    self.close_connection = True

            def version_string(self):
                return "PenzCityDevBox/%s" % APP_VERSION

        return Handler

    def start(self, directory, port):
        self.stop()
        self.directory = directory
        self.port = port
        self.server = ThreadingHTTPServer(("127.0.0.1", port), self._make_handler())
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.log("Сервер запущен: http://127.0.0.1:%d  (%s)" % (port, directory))
        return True

    def stop(self):
        if self.server:
            srv, self.server = self.server, None
            threading.Thread(target=self._shutdown, args=(srv,), daemon=True).start()
            self.log("Сервер остановлен.")

    def _shutdown(self, srv):
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass

    def log(self, msg):
        self.log_queue.put(("server", "%s  %s" % (ts_now(), msg)))

    @property
    def running(self):
        return self.server is not None


# ----------------------------------------------------------------------------
# Главное окно приложения
# ----------------------------------------------------------------------------
class DevBoxApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("%s %s — управление игрой pnz-city" % (APP_NAME, APP_VERSION))
        self.geometry("1180x760")
        self.minsize(980, 640)
        self.configure(bg=BG)
        self.option_add("*Font", ui_font(10))

        # состояние
        self.settings_vars = {}       # key -> tk.Variable
        self.sn_var = tk.StringVar(value="local")
        self.ui_queue = queue.Queue() # сообщения из фоновых потоков -> GUI
        self.game_log_queue = queue.Queue()
        self.server = GameServer(self.ui_queue)
        self.game_file_var = tk.StringVar(value=find_default_game_file())
        self.workspace_var = tk.StringVar(value=WORKSPACE_DIR)
        self.port_var = tk.StringVar(value="8080")
        self.custom_js_text = None
        self.flashvars_text = None
        self.config_xml_text = None
        self.console_text = None
        self.server_text = None
        self.analyze_text = None
        self.autoscroll_var = tk.BooleanVar(value=True)
        self.profile_listbox = None
        self.webview_window = None
        self._webview_thread = None
        self._analyzer_busy = False

        self._define_settings_vars()
        self._build_styles()
        self._build_header()
        self._build_notebook()
        self._build_statusbar()
        self.load_state()
        self.after(100, self._poll_queues)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------
    # Настройки: переменные Tk
    # ------------------------------------------------------------------
    def _define_settings_vars(self):
        st = self._state().get("settings", {})
        sn = self._state().get("socialNetwork", "local")
        for key, group, typ, default, lo, hi, label in GAME_SETTINGS:
            v = st.get(key, default)
            if typ == "bool":
                self.settings_vars[key] = tk.BooleanVar(value=bool(v))
            elif typ == "int":
                self.settings_vars[key] = tk.IntVar(value=int(v))
            elif typ == "float":
                self.settings_vars[key] = tk.DoubleVar(value=float(v))
            else:
                self.settings_vars[key] = tk.StringVar(value=str(v))
        self.sn_var.set(sn if sn else "local")

    def collect_settings(self):
        out = {}
        for key, group, typ, default, lo, hi, label in GAME_SETTINGS:
            try:
                out[key] = self.settings_vars[key].get()
            except Exception:
                out[key] = default
        return out

    # ------------------------------------------------------------------
    # Стили ttk
    # ------------------------------------------------------------------
    def _build_styles(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(8, 6, 8, 0))
        style.configure("TNotebook.Tab", background=PANEL, foreground=MUTED,
                        padding=(16, 9), font=ui_font(10))
        style.map("TNotebook.Tab",
                  background=[("selected", BG)],
                  foreground=[("selected", ACCENT_TEXT)],
                  font=[("selected", ui_font(10, True))])
        style.configure("TCheckbutton", background=BG, foreground=FG, focuscolor=BG)
        style.map("TCheckbutton", background=[("active", BG)],
                  foreground=[("active", ACCENT_TEXT)])
        style.configure("TScale", background=BG, troughcolor=ENTRY_BG)
        style.configure("Vertical.TScrollbar", background=ENTRY_BG, troughcolor=PANEL,
                        bordercolor=PANEL, arrowcolor=MUTED)
        style.configure("Horizontal.TScrollbar", background=ENTRY_BG, troughcolor=PANEL,
                        bordercolor=PANEL, arrowcolor=MUTED)
        style.configure("TSpinbox", background=ENTRY_BG, foreground=FG,
                        fieldbackground=ENTRY_BG, arrowcolor=FG, bordercolor=ENTRY_BORDER,
                        lightcolor=ENTRY_BG, darkcolor=ENTRY_BG)
        style.map("TSpinbox", bordercolor=[("focus", ACCENT)])
        style.configure("TEntry", fieldbackground=ENTRY_BG, foreground=FG,
                        bordercolor=ENTRY_BORDER, lightcolor=ENTRY_BG, darkcolor=ENTRY_BG)
        style.map("TEntry", bordercolor=[("focus", ACCENT)])
        style.configure("TCombobox", fieldbackground=ENTRY_BG, foreground=FG,
                        background=ENTRY_BG, arrowcolor=FG, bordercolor=ENTRY_BORDER)
        style.map("TCombobox",
                  fieldbackground=[("readonly", ENTRY_BG)],
                  foreground=[("readonly", FG)])
        self.option_add("*TCombobox*Listbox.background", ENTRY_BG)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")

    # ------------------------------------------------------------------
    # Общие элементы
    # ------------------------------------------------------------------
    def btn(self, parent, text, command, kind="primary", small=False):
        colors = {
            "primary": (ACCENT, ACCENT_HOVER, "#ffffff"),
            "ghost": ("#333333", "#3f3f46", FG),
            "danger": ("#5a2d2d", "#7a3a3a", "#ff9d9d"),
            "success": ("#1e5c46", "#27775a", "#ffffff"),
        }
        bg, ab, fg = colors.get(kind, colors["primary"])
        return tk.Button(parent, text=text, command=command, bg=bg, fg=fg,
                         activebackground=ab, activeforeground=fg, relief="flat",
                         bd=0, cursor="hand2", font=ui_font(9, kind == "primary"),
                         padx=8 if small else 14, pady=3 if small else 7)

    def make_label(self, parent, text, color=FG, size=10, bold=False, anchor="w"):
        return tk.Label(parent, text=text, bg=BG, fg=color, font=ui_font(size, bold),
                        anchor=anchor)

    def make_text(self, parent, height=10, mono=True, readonly=False):
        frame = tk.Frame(parent, bg=ENTRY_BORDER, bd=0)
        txt = tk.Text(frame, bg=ENTRY_BG, fg=FG, insertbackground=FG,
                      relief="flat", padx=8, pady=6, wrap="word",
                      height=height, undo=True, bd=0,
                      font=mono_font(10) if mono else ui_font(10))
        if readonly:
            txt.configure(state="disabled")
        scroll = ttk.Scrollbar(frame, command=txt.yview)
        txt.configure(yscrollcommand=scroll.set)
        txt.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        for tag, color in (("tag-info", MUTED), ("tag-ok", GREEN), ("tag-warn", YELLOW),
                           ("tag-err", RED), ("tag-accent", ACCENT_TEXT)):
            txt.tag_configure(tag, foreground=color)
        return frame, txt

    def section(self, parent, title):
        box = tk.LabelFrame(parent, text=" " + title + " ", bg=BG, fg=MUTED,
                            font=ui_font(9, True), bd=0,
                            highlightbackground=ENTRY_BORDER, highlightthickness=1)
        return box

    # ------------------------------------------------------------------
    # Каркас окна
    # ------------------------------------------------------------------
    def _build_header(self):
        head = tk.Frame(self, bg=PANEL)
        head.pack(fill="x")
        tk.Label(head, text=APP_NAME, bg=PANEL, fg=ACCENT_TEXT,
                 font=ui_font(14, True)).pack(side="left", padx=(14, 6), pady=10)
        tk.Label(head, text="панель управления pnz-city.js",
                 bg=PANEL, fg=MUTED, font=ui_font(10)).pack(side="left", pady=10)
        self.clock_lbl = tk.Label(head, text="", bg=PANEL, fg=MUTED, font=mono_font(10))
        self.clock_lbl.pack(side="right", padx=14)
        self._tick_clock()

    def _tick_clock(self):
        self.clock_lbl.configure(text=time.strftime("%d.%m.%Y  %H:%M:%S"))
        self.after(1000, self._tick_clock)

    def _build_notebook(self):
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=8, pady=(4, 0))
        self.tab_settings = tk.Frame(self.nb, bg=BG)
        self.tab_launch = tk.Frame(self.nb, bg=BG)
        self.tab_console = tk.Frame(self.nb, bg=BG)
        self.tab_analyze = tk.Frame(self.nb, bg=BG)
        self.tab_profiles = tk.Frame(self.nb, bg=BG)
        self.tab_adv = tk.Frame(self.nb, bg=BG)
        for t, title in ((self.tab_settings, "Настройки игры"),
                         (self.tab_launch, "Запуск и предпросмотр"),
                         (self.tab_console, "Консоль игры"),
                         (self.tab_analyze, "Анализатор бандла"),
                         (self.tab_profiles, "Профили"),
                         (self.tab_adv, "Дополнительно")):
            self.nb.add(t, text="  " + title + "  ")
        self._build_tab_settings()
        self._build_tab_launch()
        self._build_tab_console()
        self._build_tab_analyze()
        self._build_tab_profiles()
        self._build_tab_adv()

    def _build_statusbar(self):
        bar = tk.Frame(self, bg=PANEL)
        bar.pack(fill="x", side="bottom")
        self.status_lbl = tk.Label(bar, text="Готово", bg=PANEL, fg=MUTED,
                                   font=ui_font(9), anchor="w")
        self.status_lbl.pack(side="left", padx=12, pady=4)
        self.server_lbl = tk.Label(bar, text="сервер: остановлен", bg=PANEL, fg=MUTED,
                                   font=ui_font(9))
        self.server_lbl.pack(side="right", padx=12)
        self.hash_lbl = tk.Label(bar, text="", bg=PANEL, fg=MUTED, font=mono_font(8))
        self.hash_lbl.pack(side="right", padx=6)
        self.after(1200, self._refresh_hash_label)

    def set_status(self, msg, color=MUTED):
        self.status_lbl.configure(text=msg, fg=color)

    def _refresh_hash_label(self):
        p = self.game_file_var.get().strip()
        if p and os.path.isfile(p):
            self.hash_lbl.configure(text="sha256: %s…" % self._file_hash(p)[:16])
        else:
            self.hash_lbl.configure(text="файл игры не выбран")
        self.after(3000, self._refresh_hash_label)

    def _file_hash(self, path):
        cache = getattr(self, "_hash_cache", {})
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return "?"
        if cache.get("path") != path or cache.get("mtime") != mtime:
            cache = {"path": path, "mtime": mtime, "hash": sha256_of(path)}
            self._hash_cache = cache
        return cache["hash"]

    # ------------------------------------------------------------------
    # Вкладка 1: Настройки игры (автогенерируемая форма)
    # ------------------------------------------------------------------
    def _build_tab_settings(self):
        outer = tk.Frame(self.tab_settings, bg=BG)
        outer.pack(fill="both", expand=True, padx=12, pady=10)

        # Пресеты
        preset_bar = tk.Frame(outer, bg=BG)
        preset_bar.pack(fill="x", pady=(0, 8))
        tk.Label(preset_bar, text="Пресеты:", bg=BG, fg=MUTED,
                 font=ui_font(9, True)).pack(side="left", padx=(0, 8))
        for name, values in PRESETS:
            b = self.btn(preset_bar, name, lambda n=name: self.apply_preset(n), "ghost", small=True)
            b.pack(side="left", padx=3)
        tk.Label(preset_bar, text="Настройки применяются при старте игры, файл бандла не изменяется",
                 bg=BG, fg=MUTED, font=ui_font(9)).pack(side="right")

        # Две колонки: canvas + прокрутка
        canvas = tk.Canvas(outer, bg=BG, highlightthickness=0)
        self.settings_canvas = canvas
        vs = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        self.settings_inner = tk.Frame(canvas, bg=BG)
        canvas.create_window((0, 0), window=self.settings_inner, anchor="nw")
        self.settings_inner.bind("<Configure>",
                                 lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind_all("<MouseWheel>", self._on_mousewheel_settings)
        canvas.configure(yscrollcommand=vs.set)
        canvas.pack(side="left", fill="both", expand=True)
        vs.pack(side="right", fill="y")

        left = tk.Frame(self.settings_inner, bg=BG)
        left.pack(side="left", fill="both", expand=True, padx=(2, 6), pady=4)
        right = tk.Frame(self.settings_inner, bg=BG)
        right.pack(side="left", fill="both", expand=True, padx=(6, 2), pady=4)

        # --- Левая колонка: рендер и окно ---
        b1 = self.section(left, "Рендер и производительность")
        b1.pack(fill="x", pady=(0, 10))
        self._add_setting(b1, "FPS")
        self._add_setting(b1, "MOBILE_MOUSE_MOVE_SENSITIVITY")
        b2 = self.section(left, "Масштаб мира")
        b2.pack(fill="x", pady=(0, 10))
        self._add_setting(b2, "GLOBAL_SCALE")
        self._add_setting(b2, "WORLD_SCALE")
        self._add_setting(b2, "MIN_WORLD_SCALE")
        self._add_setting(b2, "MAX_WORLD_SCALE")
        self._add_setting(b2, "BASE_SCALE")
        self._add_setting(b2, "BASE_DPI")

        # --- Правая колонка: окно, мир, поведение ---
        b3 = self.section(right, "Окно приложения")
        b3.pack(fill="x", pady=(0, 10))
        self._add_setting(b3, "FULLSCREEN")
        self._add_setting(b3, "MIN_APPLICATION_WIDTH")
        self._add_setting(b3, "MIN_APPLICATION_HEIGHT")
        self._add_setting(b3, "START_APPLICATION_WIDTH")
        self._add_setting(b3, "START_APPLICATION_HEIGHT")
        self._add_setting(b3, "WALL_HEIGHT")

        b4 = self.section(right, "Конфигурация игры (appconfig)")
        b4.pack(fill="x", pady=(0, 10))
        row = tk.Frame(b4, bg=BG)
        row.pack(fill="x", padx=10, pady=(8, 4))
        tk.Label(row, text="Социальная сеть:", bg=BG, fg=FG, width=34,
                 anchor="w", font=ui_font(10)).pack(side="left")
        sn_values = [label for _, label in SOCIAL_NETWORKS]
        sn_map = {label: code for code, label in SOCIAL_NETWORKS}
        combo = ttk.Combobox(row, textvariable=self.sn_var, values=sn_values,
                             state="readonly", width=30)
        combo.current(max(0, [label for _, label in SOCIAL_NETWORKS].index(
            dict(SOCIAL_NETWORKS).get(self.sn_var.get(), self.sn_var.get())
            if self.sn_var.get() in dict(SOCIAL_NETWORKS).values() else "Локальный запуск (без соцсети)")))
        combo.pack(side="left")
        self.sn_map = sn_map
        self._add_setting(b4, "production")
        self._add_setting(b4, "showCursor")
        self._add_setting(b4, "collectStats")
        self._add_setting(b4, "locale")
        self._add_setting(b4, "allowedIds")
        self._add_setting(b4, "accountHost")
        self._add_setting(b4, "accountPort")

        hint = self.make_label(self.settings_inner,
                               "appconfig-ключи перехватываются прокси при старте игры: игра читает их "
                               "через getBoolean/getString/getInt. «пусто/0» = использовать значение из конфига игры.",
                               MUTED, 9)
        hint.pack(fill="x", pady=10)

    def _on_mousewheel_settings(self, e):
        # прокрутка формы настроек, если курсор над ней
        try:
            x = self.winfo_pointerx() - self.winfo_rootx()
            y = self.winfo_pointery() - self.winfo_rooty()
            w = self.winfo_containing(x, y)
            while w is not None:
                if w is self.settings_inner or getattr(w, "master", None) is self.settings_inner:
                    self.settings_canvas.yview_scroll(-1 * (e.delta // 120), "units")
                    return
                w = getattr(w, "master", None)
        except Exception:
            pass

    def _add_setting(self, parent, key):
        meta = next(s for s in GAME_SETTINGS if s[0] == key)
        _, group, typ, default, lo, hi, label = meta
        row = tk.Frame(parent, bg=BG)
        row.pack(fill="x", padx=10, pady=3)
        if typ == "bool":
            cb = ttk.Checkbutton(row, text=label, variable=self.settings_vars[key])
            cb.pack(fill="x")
            return
        tk.Label(row, text=label, bg=BG, fg=FG, width=34, anchor="w",
                 font=ui_font(10)).pack(side="left")
        var = self.settings_vars[key]
        if typ == "int":
            box = tk.Frame(row, bg=BG)
            box.pack(side="left", fill="x", expand=True)
            scale = ttk.Scale(box, from_=lo, to=hi, orient="horizontal")
            scale.pack(side="left", fill="x", expand=True)
            spin = ttk.Spinbox(box, from_=lo, to=hi, textvariable=var, width=7)
            spin.pack(side="left", padx=(8, 0))
            def on_move(v, vv=var, sp=spin):
                try:
                    if abs(float(sp.get()) - float(v)) > 0.5:
                        vv.set(int(round(float(v))))
                except Exception:
                    pass
            scale.configure(command=on_move)
            def on_var(*_):
                try:
                    scale.set(float(var.get()))
                except Exception:
                    pass
            var.trace_add("write", on_var)
            scale.set(default)
        elif typ == "float":
            scale = ttk.Scale(row, from_=lo, to=hi, orient="horizontal")
            scale.pack(side="left", fill="x", expand=True)
            val_lbl = tk.Label(row, text="", bg=BG, fg=ACCENT_TEXT, width=6,
                               font=mono_font(10), anchor="e")
            val_lbl.pack(side="left", padx=(8, 0))
            def on_move(v, vv=var, lb=val_lbl):
                f = float(v)
                vv.set(round(f, 2))
                lb.configure(text=("%.2f" % f))
            scale.configure(command=on_move)
            scale.set(default)
        else:  # str
            ent = ttk.Entry(row, textvariable=var, width=30)
            ent.pack(side="left", fill="x", expand=True)

    def apply_preset(self, name):
        values = dict(PRESETS).get(name)
        if not values:
            return
        for k, v in values.items():
            if k == "socialNetwork":
                self.sn_var.set(v)
                continue
            var = self.settings_vars.get(k)
            if var is None:
                continue
            try:
                if isinstance(var, tk.BooleanVar):
                    var.set(bool(v))
                elif isinstance(var, tk.IntVar):
                    var.set(int(v))
                elif isinstance(var, tk.DoubleVar):
                    var.set(float(v))
                else:
                    var.set(str(v))
            except Exception:
                pass
        self.set_status("Пресет применён: %s" % name, ACCENT_TEXT)

    # ------------------------------------------------------------------
    # Вкладка 2: Запуск и предпросмотр
    # ------------------------------------------------------------------
    def _build_tab_launch(self):
        outer = tk.Frame(self.tab_launch, bg=BG)
        outer.pack(fill="both", expand=True, padx=12, pady=10)

        f1 = self.section(outer, "Файлы")
        f1.pack(fill="x", pady=(0, 10))
        row = tk.Frame(f1, bg=BG)
        row.pack(fill="x", padx=10, pady=6)
        tk.Label(row, text="Файл игры (pnz-city.js):", bg=BG, fg=FG,
                 font=ui_font(10), width=26, anchor="w").pack(side="left")
        ttk.Entry(row, textvariable=self.game_file_var).pack(
            side="left", fill="x", expand=True, padx=8)
        self.btn(row, "Обзор…", self._pick_game_file, "ghost", small=True).pack(side="left")

        row2 = tk.Frame(f1, bg=BG)
        row2.pack(fill="x", padx=10, pady=6)
        tk.Label(row2, text="Рабочая папка (index.html + копия игры):", bg=BG, fg=FG,
                 font=ui_font(10), width=26, anchor="w").pack(side="left")
        ttk.Entry(row2, textvariable=self.workspace_var).pack(
            side="left", fill="x", expand=True, padx=8)
        self.btn(row2, "Обзор…", self._pick_workspace, "ghost", small=True).pack(side="left")

        f2 = self.section(outer, "Сервер и предпросмотр")
        f2.pack(fill="x", pady=(0, 10))
        row3 = tk.Frame(f2, bg=BG)
        row3.pack(fill="x", padx=10, pady=8)
        tk.Label(row3, text="Порт:", bg=BG, fg=FG, font=ui_font(10)).pack(side="left")
        ttk.Spinbox(row3, from_=1024, to=65535, textvariable=self.port_var,
                    width=8).pack(side="left", padx=(6, 16))
        self.launch_btn = self.btn(row3, "Собрать и запустить игру", self.launch_game, "primary")
        self.launch_btn.pack(side="left", padx=3)
        self.preview_btn = self.btn(row3, "Встроенный просмотр", self.open_embedded_preview, "success")
        self.preview_btn.pack(side="left", padx=3)
        self.browser_btn = self.btn(row3, "Открыть в браузере", self.open_in_browser, "ghost")
        self.browser_btn.pack(side="left", padx=3)
        self.stop_btn = self.btn(row3, "Остановить сервер", self.stop_server, "danger")
        self.stop_btn.pack(side="left", padx=3)

        info_row = tk.Frame(outer, bg=BG)
        info_row.pack(fill="x", pady=(0, 6))
        self.url_lbl = tk.Label(info_row, text="URL: —", bg=BG, fg=ACCENT_TEXT, font=mono_font(10))
        self.url_lbl.pack(side="left")
        tk.Label(info_row, text="Встроенный просмотр требует pywebview (установка — вкладка «Дополнительно»). "
                                "В режиме браузера консоль игры доступна по F12.",
                 bg=BG, fg=MUTED, font=ui_font(9)).pack(side="right")

        f3 = self.section(outer, "Журнал сервера")
        f3.pack(fill="both", expand=True)
        frame, self.server_text = self.make_text(f3, height=14)
        frame.pack(fill="both", expand=True, padx=8, pady=(4, 8))
        self.server_text.insert("1.0", "Здесь появятся запросы к локальному серверу игры.\n")

    def _pick_game_file(self):
        p = filedialog.askopenfilename(
            title="Выберите файл игры pnz-city.js",
            filetypes=[("Файлы игры JS/архивы", "*.js;*.7z;*.zip"), ("Все файлы", "*.*")])
        if p:
            self.game_file_var.set(p)
            self._hash_cache = {}

    def _pick_workspace(self):
        p = filedialog.askdirectory(title="Выберите рабочую папку")
        if p:
            self.workspace_var.set(p)

    def _resolve_game_js(self):
        """Возвращает путь к .js игры, распаковывая архив .zip/.7z при необходимости."""
        p = self.game_file_var.get().strip()
        if not p or not os.path.isfile(p):
            messagebox.showwarning("Файл игры", "Укажите файл игры pnz-city.js.")
            return None
        if p.lower().endswith(".js"):
            return p
        # архив: ищем внутри pnz-city.js
        out_dir = os.path.join(self.workspace_var.get().strip() or WORKSPACE_DIR, "_extracted")
        candidate = os.path.join(out_dir, "pnz-city.js")
        if os.path.isfile(candidate):
            return candidate
        self.set_status("Распаковка архива…", ACCENT_TEXT)
        os.makedirs(out_dir, exist_ok=True)
        try:
            if p.lower().endswith(".zip"):
                import zipfile
                with zipfile.ZipFile(p) as z:
                    names = [n for n in z.namelist()
                             if n.lower().endswith(".js") and not n.startswith("__MACOSX")]
                    if not names:
                        raise ValueError("в архиве нет .js файлов")
                    big = max(names, key=lambda n: z.getinfo(n).file_size)
                    with z.open(big) as src, open(candidate, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                inner = big
            elif p.lower().endswith(".7z"):
                try:
                    import py7zr
                except ImportError:
                    messagebox.showerror(
                        "Формат 7z",
                        "Для архивов .7z нужен модуль py7zr.\n\n"
                        "Установите его командой:\n"
                        "    pip install py7zr\n\n"
                        "Либо пересохраните игру в .zip или распакуйте архив "
                        "вручную и укажите путь к pnz-city.js.")
                    return None
                with py7zr.SevenZipFile(p) as z:
                    names = [n for n in z.getnames() if n.lower().endswith(".js")]
                    if not names:
                        raise ValueError("в архиве нет .js файлов")
                    big = max(names, key=lambda n: len(n))
                    z.extract(targets=names, path=out_dir)
                    src_path = os.path.join(out_dir, big)
                    shutil.move(src_path, candidate)
                inner = big
            else:
                messagebox.showerror("Файл игры",
                                     "Неизвестный формат: %s\nНужен pnz-city.js, .zip или .7z."
                                     % os.path.basename(p))
                return None
            self.ui_queue.put(("server", "%s  из архива извлечён %s (%s)" %
                               (ts_now(), inner, human_size(os.path.getsize(candidate)))))
            return candidate
        except Exception as e:
            messagebox.showerror("Архив", "Не удалось распаковать архив: %s" % e)
            return None

    # ---------------- сборка workspace ----------------
    def build_workspace(self, quiet=False):
        js = self._resolve_game_js()
        if not js:
            return None
        ws = self.workspace_var.get().strip() or WORKSPACE_DIR
        os.makedirs(ws, exist_ok=True)
        game_copy = os.path.join(ws, "pnz-city.js")
        src_hash = self._file_hash(js)
        if not os.path.isfile(game_copy) or self._file_hash(game_copy) != src_hash:
            if not quiet:
                self.set_status("Копирование файла игры (первый запуск)…", ACCENT_TEXT)
            shutil.copyfile(js, game_copy)
        html = self._render_index_html(game_copy_name="pnz-city.js")
        html_path = os.path.join(ws, "index.html")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html)
        return ws, html_path, game_copy

    def _render_index_html(self, game_copy_name="pnz-city.js"):
        settings = self.collect_settings()
        cfg = {}
        for key, group, typ, default, lo, hi, label in GAME_SETTINGS:
            v = settings[key]
            if typ == "str":
                if str(v).strip() == "":
                    continue
                cfg[key] = str(v)
            elif typ == "int":
                if key == "accountPort" and int(v) == 0:
                    continue
                cfg[key] = int(v)
            elif typ == "float":
                cfg[key] = round(float(v), 3)
            else:
                cfg[key] = bool(v)
        ac = {}
        for key, group, typ, default, lo, hi, label in GAME_SETTINGS:
            if group != "appconfig":
                continue
            v = settings[key]
            if typ == "bool":
                ac[key] = bool(v)
            elif typ == "int":
                if key == "accountPort" and int(v) == 0:
                    continue
                ac[key] = int(v)
            else:
                if str(v).strip() == "":
                    continue
                ac[key] = str(v)
        overrides = {
            "config": cfg,
            "appconfig": ac,
            "socialNetwork": self.sn_map.get(self.sn_var.get(), self.sn_var.get()),
        }
        flashvars = {}
        text = (self.flashvars_text.get("1.0", "end-1c") if self.flashvars_text else "").strip()
        for line in text.splitlines():
            line = line.strip()
            if not line or "=" not in line:
                continue
            k, _, v = line.partition("=")
            flashvars[k.strip()] = v.strip()
        params = dict(flashvars)
        xml = (self.config_xml_text.get("1.0", "end-1c") if self.config_xml_text else "").strip()
        if xml:
            params["config"] = xml
        custom_js = (self.custom_js_text.get("1.0", "end-1c") if self.custom_js_text else "").strip()
        # отбрасываем «пустой» пользовательский JS (только комментарии и пробелы)
        meaningful = [ln for ln in custom_js.splitlines()
                      if ln.strip() and not ln.strip().startswith("//")]
        html = (INDEX_TEMPLATE
                .replace("__TITLE__", "PenzCity — %s" % APP_NAME)
                .replace("__GAME_FILE__", game_copy_name)
                .replace("__OVERRIDES_JSON__", json.dumps(overrides, ensure_ascii=False))
                .replace("__PARAMS_JSON__", json.dumps(params, ensure_ascii=False)))
        if meaningful:
            html = html.replace("</body>", "<script>\n%s\n</script>\n</body>" % custom_js)
        self._last_overrides = overrides
        self._last_params = params
        return html

    # ---------------- сервер ----------------
    def _validate_port(self):
        try:
            port = int(self.port_var.get())
            if not (1024 <= port <= 65535):
                raise ValueError
            return port
        except ValueError:
            messagebox.showwarning("Порт", "Порт должен быть числом 1024–65535.")
            return None

    def start_server(self, ws):
        port = self._validate_port()
        if port is None:
            return False
        try:
            self.server.start(ws, port)
        except OSError as e:
            messagebox.showerror("Сервер", "Не удалось занять порт %d: %s" % (port, e))
            return False
        self.url_lbl.configure(text="URL: http://127.0.0.1:%d/index.html" % port)
        self._update_server_label()
        return True

    def _update_server_label(self):
        if self.server.running:
            self.server_lbl.configure(
                text="сервер: http://127.0.0.1:%d" % self.server.port, fg=GREEN)
        else:
            self.server_lbl.configure(text="сервер: остановлен", fg=MUTED)

    def launch_game(self):
        built = self.build_workspace()
        if not built:
            return
        ws, html_path, game_copy = built
        if not self.start_server(ws):
            return
        self.save_state()
        self._launch_webview(html_path)

    def stop_server(self):
        self.server.stop()
        self.webview_window = None
        self._update_server_label()
        self.set_status("Сервер остановлен", MUTED)

    def open_in_browser(self):
        port = self._validate_port()
        if port is None:
            return
        if not self.server.running:
            built = self.build_workspace(quiet=True)
            if not built or not self.start_server(built[0]):
                return
        url = "http://127.0.0.1:%d/index.html" % self.server.port
        webbrowser.open(url)
        self.set_status("Открыто в браузере: %s" % url, ACCENT_TEXT)

    def open_embedded_preview(self):
        port = self._validate_port()
        if port is None:
            return
        if not self.server.running:
            built = self.build_workspace(quiet=True)
            if not built or not self.start_server(built[0]):
                return
        url = "http://127.0.0.1:%d/index.html" % self.server.port
        self._launch_webview(url)

    # ---------------- встроенный просмотр (pywebview) ----------------
    def _launch_webview(self, url):
        try:
            import webview  # noqa
        except ImportError:
            self.set_status("pywebview не установлен — открываю в браузере", YELLOW)
            self.ui_queue.put(("server", "%s  pywebview не найден. Установите его на вкладке "
                                     "«Дополнительно», кнопка «Установить pywebview»." % ts_now()))
            webbrowser.open(url)
            return
        if self._webview_thread and self._webview_thread.is_alive():
            self.set_status("Окно предпросмотра уже открыто", YELLOW)
            return
        self._webview_thread = threading.Thread(
            target=self._webview_worker, args=(url,), daemon=True)
        self._webview_thread.start()
        self.set_status("Предпросмотр запущен: %s" % url, GREEN)

    def _webview_worker(self, url):
        import webview
        win = webview.create_window(
            "PenzCity — предпросмотр (%s)" % APP_NAME, url,
            width=1280, height=820, background_color="#0d0d0d")
        self.webview_window = win
        self._start_log_poller(win)
        try:
            webview.start(private_mode=False)
        except Exception as e:
            self.ui_queue.put(("server", "%s  окно предпросмотра закрыто: %s" % (ts_now(), e)))
        self.webview_window = None

    def _start_log_poller(self, win):
        def poll():
            while self.webview_window is win:
                try:
                    raw = win.evaluate_js(
                        "(function(){var L=window.__devboxLog||[];"
                        "if(!L.length)return '[]';"
                        "return JSON.stringify(L.splice(0,400));})()")
                    if raw:
                        for item in json.loads(raw):
                            self.game_log_queue.put(item)
                except Exception:
                    time.sleep(1.0)
                    continue
                time.sleep(0.5)
        threading.Thread(target=poll, daemon=True).start()

    # ------------------------------------------------------------------
    # Вкладка 3: Консоль игры
    # ------------------------------------------------------------------
    def _build_tab_console(self):
        outer = tk.Frame(self.tab_console, bg=BG)
        outer.pack(fill="both", expand=True, padx=12, pady=10)
        bar = tk.Frame(outer, bg=BG)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Checkbutton(bar, text="Автопрокрутка", variable=self.autoscroll_var).pack(side="left")
        self.btn(bar, "Очистить", self._clear_console, "ghost", small=True).pack(side="left", padx=6)
        self.btn(bar, "Сохранить лог…", self._save_console, "ghost", small=True).pack(side="left", padx=6)
        self.console_count_lbl = tk.Label(bar, text="сообщений: 0", bg=BG, fg=MUTED, font=ui_font(9))
        self.console_count_lbl.pack(side="right")
        frame, self.console_text = self.make_text(outer, height=24)
        frame.pack(fill="both", expand=True)
        self._console_count = 0
        self.console_text.insert("1.0",
            "Консоль игры перехватывает console.log/info/warn/error и ошибки страницы.\n"
            "Лог появляется при запуске через «Встроенный просмотр» (pywebview).\n"
            "В режиме браузера используйте F12.\n")

    def _append_console(self, item):
        level = str(item.get("level", "INFO"))
        tag = {"INFO": "tag-info", "LOG": "tag-info", "WARN": "tag-warn",
               "ERROR": "tag-err"}.get(level, "tag-accent")
        t = time.strftime("%H:%M:%S", time.localtime(item.get("t", time.time() * 1000) / 1000))
        self.console_text.insert("end", "[%s] [%s] %s\n" % (t, level, item.get("msg", "")),
                                 (tag,))
        self._console_count += 1
        if self._console_count % 10 == 0:
            self.console_count_lbl.configure(text="сообщений: %d" % self._console_count)
        if self.autoscroll_var.get():
            self.console_text.see("end")

    def _clear_console(self):
        self.console_text.configure(state="normal")
        self.console_text.delete("1.0", "end")
        self._console_count = 0
        self.console_count_lbl.configure(text="сообщений: 0")

    def _save_console(self):
        p = filedialog.asksaveasfilename(
            title="Сохранить лог игры", defaultextension=".log",
            initialfile="penzcity_game.log",
            filetypes=[("Лог", "*.log;*.txt"), ("Все файлы", "*.*")])
        if p:
            with open(p, "w", encoding="utf-8") as f:
                f.write(self.console_text.get("1.0", "end-1c"))
            self.set_status("Лог сохранён: %s" % p, GREEN)

    # ------------------------------------------------------------------
    # Вкладка 4: Анализатор бандла
    # ------------------------------------------------------------------
    def _build_tab_analyze(self):
        outer = tk.Frame(self.tab_analyze, bg=BG)
        outer.pack(fill="both", expand=True, padx=12, pady=10)
        bar = tk.Frame(outer, bg=BG)
        bar.pack(fill="x", pady=(0, 8))
        self.btn(bar, "Просканировать файл игры", self.run_analyzer, "primary").pack(side="left")
        tk.Label(bar, text="Статический разбор pnz-city.js: движок, версия, соцсети, музыка, "
                           "константы Config, URL-адреса",
                 bg=BG, fg=MUTED, font=ui_font(9)).pack(side="left", padx=10)
        frame, self.analyze_text = self.make_text(outer, height=26)
        frame.pack(fill="both", expand=True)
        self.analyze_text.insert("1.0", "Нажмите «Просканировать файл игры».\n")

    def run_analyzer(self):
        if self._analyzer_busy:
            return
        js = self._resolve_game_js()
        if not js:
            return
        self._analyzer_busy = True
        self.set_status("Анализ файла…", ACCENT_TEXT)
        threading.Thread(target=self._analyzer_worker, args=(js,), daemon=True).start()

    def _analyzer_worker(self, js):
        try:
            result = analyze_bundle(js)
            self.ui_queue.put(("analyze", result))
        except Exception as e:
            self.ui_queue.put(("analyze", "Ошибка анализа: %r" % e))
        finally:
            self._analyzer_busy = False

    # ------------------------------------------------------------------
    # Вкладка 5: Профили
    # ------------------------------------------------------------------
    def _build_tab_profiles(self):
        outer = tk.Frame(self.tab_profiles, bg=BG)
        outer.pack(fill="both", expand=True, padx=12, pady=10)
        left = tk.Frame(outer, bg=BG)
        left.pack(side="left", fill="y", padx=(0, 12))
        tk.Label(left, text="Сохранённые профили:", bg=BG, fg=MUTED,
                 font=ui_font(9, True), anchor="w").pack(fill="x")
        self.profile_listbox = tk.Listbox(left, bg=ENTRY_BG, fg=FG, selectbackground=ACCENT,
                                          relief="flat", width=34, height=18,
                                          font=mono_font(10))
        self.profile_listbox.pack(fill="y", expand=True, pady=6)
        self.profile_listbox.bind("<Double-Button-1>", lambda e: self.load_profile())
        right = tk.Frame(outer, bg=BG)
        right.pack(side="left", fill="both", expand=True)
        name_row = tk.Frame(right, bg=BG)
        name_row.pack(fill="x")
        tk.Label(name_row, text="Имя профиля:", bg=BG, fg=FG, font=ui_font(10)).pack(side="left")
        self.profile_name_var = tk.StringVar(value="мой профиль")
        ttk.Entry(name_row, textvariable=self.profile_name_var, width=32).pack(
            side="left", padx=8, fill="x", expand=True)
        btns = tk.Frame(right, bg=BG)
        btns.pack(fill="x", pady=8)
        self.btn(btns, "Сохранить текущие настройки", self.save_profile, "primary").pack(side="left", padx=2)
        self.btn(btns, "Загрузить выбранный", self.load_profile, "success").pack(side="left", padx=2)
        self.btn(btns, "Удалить", self.delete_profile, "danger").pack(side="left", padx=2)
        self.btn(btns, "Обновить список", self.refresh_profiles, "ghost").pack(side="left", padx=2)
        info = self.make_text(right, height=12, mono=False, readonly=True)[1]
        info.pack(fill="both", expand=True, pady=(6, 0))
        info.configure(state="normal")
        info.insert("1.0",
            "Профиль хранит все настройки вкладки «Настройки игры», социальную сеть и "
            "содержимое вкладки «Дополнительно» (свой JS, flashVars, config XML).\n\n"
            "Профили лежат в папке profiles рядом с программой и являются обычными "
            "JSON-файлами — их можно переносить между компьютерами.\n\n"
            "Текущие настройки также автоматически сохраняются между запусками "
            "программы (devbox_state.json).")
        info.configure(state="disabled")
        self.refresh_profiles()

    def refresh_profiles(self):
        os.makedirs(PROFILES_DIR, exist_ok=True)
        self.profile_listbox.delete(0, "end")
        for name in sorted(os.listdir(PROFILES_DIR)):
            if name.endswith(".json"):
                self.profile_listbox.insert("end", name[:-5])

    def save_profile(self):
        name = self.profile_name_var.get().strip()
        if not name:
            messagebox.showinfo("Профиль", "Введите имя профиля.")
            return
        os.makedirs(PROFILES_DIR, exist_ok=True)
        data = {
            "name": name,
            "saved": time.strftime("%Y-%m-%d %H:%M:%S"),
            "settings": self.collect_settings(),
            "socialNetwork": self.sn_map.get(self.sn_var.get(), self.sn_var.get()),
            "custom_js": self.custom_js_text.get("1.0", "end-1c") if self.custom_js_text else "",
            "flashvars": self.flashvars_text.get("1.0", "end-1c") if self.flashvars_text else "",
            "config_xml": self.config_xml_text.get("1.0", "end-1c") if self.config_xml_text else "",
        }
        path = os.path.join(PROFILES_DIR, name + ".json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        self.refresh_profiles()
        self.set_status("Профиль сохранён: %s" % name, GREEN)

    def load_profile(self):
        sel = self.profile_listbox.curselection()
        if not sel:
            messagebox.showinfo("Профиль", "Выберите профиль в списке.")
            return
        name = self.profile_listbox.get(sel[0])
        path = os.path.join(PROFILES_DIR, name + ".json")
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            messagebox.showerror("Профиль", "Не удалось прочитать профиль: %s" % e)
            return
        settings = data.get("settings", {})
        for key, group, typ, default, lo, hi, label in GAME_SETTINGS:
            if key not in settings:
                continue
            var = self.settings_vars[key]
            try:
                if typ == "bool":
                    var.set(bool(settings[key]))
                elif typ == "int":
                    var.set(int(settings[key]))
                elif typ == "float":
                    var.set(float(settings[key]))
                else:
                    var.set(str(settings[key]))
            except Exception:
                pass
        sn = data.get("socialNetwork", "local")
        label = dict(SOCIAL_NETWORKS).get(sn, sn)
        if label in self.sn_map:
            self.sn_var.set(label)
        if self.custom_js_text is not None:
            self.custom_js_text.delete("1.0", "end")
            self.custom_js_text.insert("1.0", data.get("custom_js", ""))
        if self.flashvars_text is not None:
            self.flashvars_text.delete("1.0", "end")
            self.flashvars_text.insert("1.0", data.get("flashvars", ""))
        if self.config_xml_text is not None:
            self.config_xml_text.delete("1.0", "end")
            self.config_xml_text.insert("1.0", data.get("config_xml", ""))
        self.set_status("Профиль загружен: %s" % name, ACCENT_TEXT)

    def delete_profile(self):
        sel = self.profile_listbox.curselection()
        if not sel:
            return
        name = self.profile_listbox.get(sel[0])
        if messagebox.askyesno("Профиль", "Удалить профиль «%s»?" % name):
            try:
                os.remove(os.path.join(PROFILES_DIR, name + ".json"))
            except OSError:
                pass
            self.refresh_profiles()

    # ------------------------------------------------------------------
    # Вкладка 6: Дополнительно
    # ------------------------------------------------------------------
    def _build_tab_adv(self):
        outer = tk.Frame(self.tab_adv, bg=BG)
        outer.pack(fill="both", expand=True, padx=12, pady=10)

        f0 = self.section(outer, "Инструменты")
        f0.pack(fill="x", pady=(0, 10))
        row = tk.Frame(f0, bg=BG)
        row.pack(fill="x", padx=10, pady=8)
        self.btn(row, "Установить pywebview (встроенный браузер)",
                 self.install_webview, "primary").pack(side="left", padx=2)
        self.btn(row, "Проверка окружения", self.check_environment, "ghost").pack(side="left", padx=2)
        self.btn(row, "Экспорт автономного HTML", self.export_standalone, "success").pack(side="left", padx=2)
        tk.Label(f0, text="Автономный HTML = игра + обёртка в одном файле "
                          "(страница открывается двойным кликом, сервер не нужен)",
                 bg=BG, fg=MUTED, font=ui_font(9)).pack(fill="x", padx=10, pady=(0, 8))

        f1 = self.section(outer, "Свой JavaScript (выполняется после настроек, перед запуском игры)")
        f1.pack(fill="both", expand=True, pady=(0, 10))
        frame, self.custom_js_text = self.make_text(f1, height=7)
        frame.pack(fill="both", expand=True, padx=8, pady=(2, 8))
        self.custom_js_text.insert("1.0",
            "// Пример: дополнительная отладка\n"
            "// console.info('[MyMod] запущен');\n")

        f2 = self.section(outer, "FlashVars (ключ=значение, передаются в new Main({...}))")
        f2.pack(fill="both", expand=True, pady=(0, 10))
        frame2, self.flashvars_text = self.make_text(f2, height=5)
        frame2.pack(fill="both", expand=True, padx=8, pady=(2, 8))
        self.flashvars_text.insert("1.0", "nav=city\n")

        f3 = self.section(outer, "Свой config XML (необязательно; иначе используется встроенный конфиг игры)")
        f3.pack(fill="both", expand=True)
        frame3, self.config_xml_text = self.make_text(f3, height=5)
        frame3.pack(fill="both", expand=True, padx=8, pady=(2, 8))
        self.config_xml_text.insert("1.0", "")

    # ------------------------------------------------------------------
    # Инструменты
    # ------------------------------------------------------------------
    def install_webview(self):
        self.set_status("Установка pywebview…", ACCENT_TEXT)
        def worker():
            try:
                r = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--quiet", "pywebview"],
                    capture_output=True, text=True, timeout=600)
                if r.returncode == 0:
                    self.ui_queue.put(("server", "%s  pywebview установлен успешно." % ts_now()))
                    self.ui_queue.put(("status", ("pywebview установлен — перезапустите программу", GREEN)))
                else:
                    self.ui_queue.put(("server", "%s  pip завершился с кодом %d\n%s" %
                                       (ts_now(), r.returncode, (r.stderr or r.stdout)[-500:])))
                    self.ui_queue.put(("status", ("Не удалось установить pywebview", RED)))
            except Exception as e:
                self.ui_queue.put(("server", "%s  ошибка установки: %r" % (ts_now(), e)))
                self.ui_queue.put(("status", ("Ошибка установки pywebview", RED)))
        threading.Thread(target=worker, daemon=True).start()

    def check_environment(self):
        lines = ["Проверка окружения  (%s)" % ts_now(), "-" * 60]
        lines.append("Python:        %s  (%s)" % (sys.version.split()[0], sys.platform))
        try:
            import tkinter
            lines.append("tkinter:       %s  OK" % tkinter.TkVersion)
        except Exception as e:
            lines.append("tkinter:       ОШИБКА %r" % e)
        try:
            import webview
            lines.append("pywebview:     %s  OK (встроенный просмотр доступен)" %
                         getattr(webview, "__version__", "?"))
        except ImportError:
            lines.append("pywebview:     не установлен (доступен режим браузера)")
        js = self.game_file_var.get().strip()
        if js and os.path.isfile(js):
            lines.append("Файл игры:     %s" % js)
            lines.append("Размер:        %s" % human_size(os.path.getsize(js)))
            lines.append("SHA-256:       %s" % self._file_hash(js))
        else:
            lines.append("Файл игры:     не выбран")
        ws = self.workspace_var.get().strip()
        lines.append("Рабочая папка: %s%s" % (ws, "" if os.path.isdir(ws) else "  (будет создана)"))
        if self.server.running:
            lines.append("Сервер:        запущен на порту %d" % self.server.port)
        else:
            lines.append("Сервер:        остановлен")
        box = "\n".join(lines)
        self.nb.select(self.tab_console)
        self.console_text.insert("end", "\n" + box + "\n", ("tag-ok",))
        self.console_text.see("end")

    def export_standalone(self):
        js = self._resolve_game_js()
        if not js:
            return
        p = filedialog.asksaveasfilename(
            title="Куда сохранить автономный HTML", defaultextension=".html",
            initialfile="penzcity_standalone.html",
            filetypes=[("HTML", "*.html"), ("Все файлы", "*.*")])
        if not p:
            return
        self.set_status("Сборка автономного HTML (копирование 62 МБ)…", ACCENT_TEXT)
        def worker():
            try:
                with open(js, "r", encoding="utf-8", errors="replace") as f:
                    code = f.read()
                html = self._render_index_html(game_copy_name="__INLINE__")
                html = html.replace('<script src="__INLINE__"></script>',
                                    "<script>\n%s\n</script>" % code)
                with open(p, "w", encoding="utf-8") as f:
                    f.write(html)
                self.ui_queue.put(("server", "%s  автономный HTML сохранён: %s (%s)" %
                                   (ts_now(), p, human_size(os.path.getsize(p)))))
                self.ui_queue.put(("status", ("Автономный HTML готов", GREEN)))
            except Exception as e:
                self.ui_queue.put(("server", "%s  ошибка экспорта: %r" % (ts_now(), e)))
                self.ui_queue.put(("status", ("Ошибка экспорта", RED)))
        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Состояние между запусками
    # ------------------------------------------------------------------
    def _state(self):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def load_state(self):
        st = self._state()
        if not st:
            return
        try:
            self.game_file_var.set(st.get("game_file", self.game_file_var.get()))
            self.workspace_var.set(st.get("workspace", self.workspace_var.get()))
            self.port_var.set(str(st.get("port", self.port_var.get())))
            if self.custom_js_text is not None:
                self.custom_js_text.delete("1.0", "end")
                self.custom_js_text.insert("1.0", st.get("custom_js", ""))
            if self.flashvars_text is not None:
                self.flashvars_text.delete("1.0", "end")
                self.flashvars_text.insert("1.0", st.get("flashvars", "nav=city\n"))
            if self.config_xml_text is not None:
                self.config_xml_text.delete("1.0", "end")
                self.config_xml_text.insert("1.0", st.get("config_xml", ""))
        except Exception:
            pass

    def save_state(self):
        data = {
            "game_file": self.game_file_var.get(),
            "workspace": self.workspace_var.get(),
            "port": self.port_var.get(),
            "settings": self.collect_settings(),
            "socialNetwork": self.sn_map.get(self.sn_var.get(), self.sn_var.get()),
            "custom_js": self.custom_js_text.get("1.0", "end-1c") if self.custom_js_text else "",
            "flashvars": self.flashvars_text.get("1.0", "end-1c") if self.flashvars_text else "",
            "config_xml": self.config_xml_text.get("1.0", "end-1c") if self.config_xml_text else "",
        }
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _on_close(self):
        self.save_state()
        self.server.stop()
        self.webview_window = None
        self.destroy()

    # ------------------------------------------------------------------
    # Очереди из фоновых потоков
    # ------------------------------------------------------------------
    def _poll_queues(self):
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "server":
                    self.server_text.insert("end", payload + "\n")
                    self.server_text.see("end")
                elif kind == "status":
                    msg, color = payload
                    self.set_status(msg, color)
                elif kind == "analyze":
                    self.nb.select(self.tab_analyze)
                    self.analyze_text.configure(state="normal")
                    self.analyze_text.delete("1.0", "end")
                    self.analyze_text.insert("1.0", payload)
                    self.set_status("Анализ завершён", GREEN)
        except queue.Empty:
            pass
        try:
            while True:
                item = self.game_log_queue.get_nowait()
                self._append_console(item)
        except queue.Empty:
            pass
        self._update_server_label()
        self.after(300, self._poll_queues)


# ----------------------------------------------------------------------------
# Анализатор бандла (статический разбор, работает без запуска игры)
# ----------------------------------------------------------------------------
def analyze_bundle(path):
    size = os.path.getsize(path)
    lines = []
    lines.append("АНАЛИЗ ФАЙЛА ИГРЫ")
    lines.append("=" * 74)
    lines.append("Файл:      %s" % path)
    lines.append("Размер:    %s" % human_size(size))
    lines.append("SHA-256:   %s" % sha256_of(path))
    lines.append("")

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        data = f.read()

    lines.append("ДВИЖОК И ПРОИСХОЖДЕНИЕ")
    lines.append("-" * 74)
    checks = [
        ("OpenFL (порт Flash в HTML5, canvas)", "openfl.display.Stage"),
        ("Apache Royale (компилятор AS3 в JS)", "org.apache.royale"),
        ("Closure Compiler / goog.exportSymbol", "goog.exportSymbol"),
        ("Класс игры penzville", "penzville.Config"),
        ("Аудио Howler", "class MyHowl"),
        ("Своя ABP-упаковка ресурсов", "adept.abp"),
        ("Строки исходного ActionScript", "AsyncErrorEvent"),
    ]
    for label, needle in checks:
        count = data.count(needle)
        mark = "да" if count else "нет"
        lines.append("  %-42s %-4s (вхождений: %d)" % (label, mark, count))
    lines.append("  %-42s %s" % ("Идентификация игры", "Penzville (pnz-city)"))
    lines.append("")

    import re as _re
    from collections import Counter as _Counter
    versions = _re.findall(r'"(\d+\.\d+\.\d+)"', data)
    vc = _Counter(versions).most_common(6)
    lines.append("ВЕРСИИ (строки вида x.y.z)")
    lines.append("-" * 74)
    for v, n in vc:
        lines.append("  %s   (встречается %d раз)" % (v, n))
    lines.append("")

    lines.append("КОНСТАНТЫ penzville.Config.* (найденные присваивания)")
    lines.append("-" * 74)
    seen = {}
    for m in _re.finditer(r"penzville\.Config\.([A-Za-z_]\w*) = ([^;\n]{1,70});", data):
        name = m.group(1)
        val = m.group(2).strip()
        if name not in seen:
            seen[name] = val
    for name in sorted(seen):
        val = seen[name]
        if len(val) > 60:
            val = val[:57] + "..."
        lines.append("  penzville.Config.%-32s = %s" % (name, val))
    lines.append("")
    lines.append("Ключи appconfig, которые игра читает из кода:")
    lines.append("  " + ", ".join(KNOWN_APPCONFIG_KEYS))
    lines.append("")

    sns = sorted(set(_re.findall(
        r'adept\.social\.SocialNetworks\.([A-Za-z_]\w*) = "([a-zA-Z]+)"', data)))
    lines.append("ПОДДЕРЖИВАЕМЫЕ СОЦИАЛЬНЫЕ СЕТИ (%d)" % len(sns))
    lines.append("-" * 74)
    for const, val in sns:
        lines.append("  %-22s -> \"%s\"" % (const, val))
    lines.append("")

    music = sorted(set(_re.findall(r'"(music/[^"\n]+?\.mp3)"', data)))
    lines.append("МУЗЫКАЛЬНЫЕ ТРЕКИ (обнаружено %d)" % len(music))
    lines.append("-" * 74)
    for m in music[:40]:
        lines.append("  " + m)
    if len(music) > 40:
        lines.append("  ... и ещё %d" % (len(music) - 40))
    lines.append("")

    urls = sorted(set(_re.findall(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%-]{4,90}", data)))
    lines.append("АДРЕСА СЕРВЕРОВ И CDN (%d уникальных)" % len(urls))
    lines.append("-" * 74)
    for u in urls[:40]:
        lines.append("  " + u)
    if len(urls) > 40:
        lines.append("  ... и ещё %d" % (len(urls) - 40))
    lines.append("")
    lines.append("Как запустить: вкладка «Запуск и предпросмотр» -> «Собрать и запустить игру».")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# Точка входа
# ----------------------------------------------------------------------------
def main():
    pick_fonts()
    app = DevBoxApp()
    app.mainloop()


if __name__ == "__main__":
    main()
