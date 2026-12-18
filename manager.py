"""Manage real Windows game instances and the existing MoonLoader file API."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import psutil
import lua_api

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / 'profiles.json'


def canonical(path):
    return os.path.normcase(os.path.realpath(path))


def validate_profiles(profiles):
    directories = set()
    for profile in profiles:
        exe = Path(profile['exe'])
        if not exe.is_file() or exe.suffix.lower() != '.exe':
            raise ValueError(f"Не найден EXE профиля {profile['name']}")
        directory = canonical(exe.parent)
        if directory in directories:
            raise ValueError('У каждого профиля должна быть отдельная папка игры.')
        directories.add(directory)
        if not (exe.parent / 'moonloader' / 'az_miner.lua').is_file():
            raise ValueError(f"В папке {exe.parent} отсутствует moonloader/az_miner.lua")
        if not isinstance(profile.get('args', []), list):
            raise ValueError('Аргументы запуска должны быть JSON-массивом строк.')
        if any(not isinstance(value, str) for value in profile.get('args', [])):
            raise ValueError('Каждый аргумент должен быть строкой.')


def find_processes(profile):
    target = canonical(profile['exe'])
    found = []
    for process in psutil.process_iter(['pid', 'exe']):
        try:
            if process.info['exe'] and canonical(process.info['exe']) == target:
                found.append(process)
        except (psutil.Error, OSError):
            continue
    return found


class Windows:
    def __init__(self):
        self.api = ctypes.WinDLL('user32', use_last_error=True)
        self.callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.api.EnumWindows.argtypes = [self.callback_type, wintypes.LPARAM]
        self.api.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.api.IsWindowVisible.argtypes = [wintypes.HWND]
        self.api.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.BOOL]
        self.api.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.api.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.api.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]

    def handles(self, pids):
        result = []
        def visit(hwnd, _):
            pid = wintypes.DWORD()
            self.api.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and self.api.IsWindowVisible(hwnd):
                result.append(hwnd)
            return True
        self.api.EnumWindows(self.callback_type(visit), 0)
        return result

    def tile(self, handles):
        rect = wintypes.RECT()
        if not self.api.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        columns = min(5, math.ceil(math.sqrt(len(handles))))
        rows = math.ceil(len(handles) / columns)
        width = (rect.right - rect.left) // columns
        height = (rect.bottom - rect.top) // rows
        for index, handle in enumerate(handles):
            self.api.ShowWindow(handle, 9)
            if not self.api.MoveWindow(handle, rect.left + index % columns * width,
                                       rect.top + index // columns * height, width, height, True):
                raise ctypes.WinError(ctypes.get_last_error())


class Manager:
    def __init__(self, root):
        self.root = root
        self.windows = Windows()
        self.profiles = []
        self.events = queue.Queue()
        self.pending = set()
        self.launches = {}
        self.launch_queue = []
        root.title('Arizona — управление окнами')
        root.geometry('1050x540')
        style = ttk.Style(root)
        style.theme_use('clam')
        style.configure('Treeview', rowheight=30)
        bar = ttk.Frame(root, padding=12)
        bar.pack(fill='x')
        for label, action in [('Добавить профиль', self.add), ('Удалить', self.remove),
                              ('Запустить', self.launch_selected), ('Запустить все', self.launch_all),
                              ('Разложить окна', self.tile), ('Закрыть игру', self.close_game)]:
            ttk.Button(bar, text=label, command=action).pack(side='left', padx=3)
        self.table = ttk.Treeview(root, columns=('name', 'pid', 'memory', 'bot', 'timers', 'path'), show='headings')
        for name, title, width in [('name','Профиль',120),('pid','PID',70),('memory','ОЗУ, МБ',85),
                                   ('bot','Статус бота',170),('timers','Таймеры',70),('path','Игра',380)]:
            self.table.heading(name, text=title)
            self.table.column(name, width=width)
        self.table.pack(fill='both', expand=True, padx=15)
        commands = ttk.Frame(root, padding=12)
        commands.pack(fill='x')
        for label, command in [('Начать добычу', 'mine_on'), ('Пауза', 'pause'),
                                ('Продолжить', 'resume'), ('Остановить добычу', 'mine_off')]:
            ttk.Button(commands, text=label, command=lambda c=command: self.command(c)).pack(side='left', padx=4)
        self.status = tk.StringVar(value='Добавьте отдельные копии игры. Для раскладки включите оконный режим в игре.')
        ttk.Label(root, textvariable=self.status, wraplength=1000, padding=12).pack(fill='x')
        root.protocol('WM_DELETE_WINDOW', self.quit)
        try:
            if CONFIG.exists():
                self.profiles = json.loads(CONFIG.read_text(encoding='utf-8'))
                if not isinstance(self.profiles, list) or len(self.profiles) > 10:
                    raise ValueError('profiles.json должен содержать не более десяти профилей')
                validate_profiles(self.profiles)
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.profiles = []
            messagebox.showerror('Настройки', str(error))
        for index in range(len(self.profiles)):
            self.table.insert('', 'end', iid=str(index))
        self.refresh()

    def selected(self):
        return [int(index) for index in self.table.selection()]

    def save(self):
        temporary = CONFIG.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.profiles, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(CONFIG)

    def add(self):
        if len(self.profiles) >= 10:
            messagebox.showinfo('Профили', 'Уже добавлено десять профилей.')
            return
        path = filedialog.askopenfilename(title='Выберите gta_sa.exe отдельной копии игры', filetypes=[('Программа Windows', '*.exe')])
        if not path:
            return
        profile = {'name': f'Бот {len(self.profiles) + 1}', 'exe': path, 'args': []}
        try:
            validate_profiles(self.profiles + [profile])
            self.profiles.append(profile)
            self.save()
        except (ValueError, OSError) as error:
            if self.profiles and self.profiles[-1] is profile:
                self.profiles.pop()
            messagebox.showerror('Профиль', str(error))
            return
        self.table.insert('', 'end', iid=str(len(self.profiles)-1))

    def remove(self):
        if self.pending or self.launch_queue:
            messagebox.showinfo('Профили', 'Дождитесь выполнения команд и очереди запуска.')
            return
        indices = self.selected()
        if not indices:
            return
        if not messagebox.askyesno('Удалить профиль', 'Удалить выбранные профили из списка?'):
            return
        old = self.profiles[:]
        self.profiles = [p for i,p in enumerate(self.profiles) if i not in indices]
        try:
            self.save()
        except OSError as error:
            self.profiles = old
            messagebox.showerror('Сохранение', str(error))
            return
        self.table.delete(*self.table.get_children())
        for index in range(len(self.profiles)):
            self.table.insert('', 'end', iid=str(index))

    def launch(self, index):
        profile = self.profiles[index]
        previous = self.launches.get(index)
        if find_processes(profile) or (previous and previous.poll() is None):
            return
        validate_profiles([profile])
        self.launches[index] = subprocess.Popen([profile['exe'], *profile.get('args', [])],
                                                 cwd=Path(profile['exe']).parent)

    def launch_selected(self):
        for index in self.selected():
            try:
                self.launch(index)
            except (OSError, ValueError) as error:
                messagebox.showerror('Запуск', str(error))

    def launch_all(self):
        if not self.launch_queue:
            self.launch_queue = list(range(len(self.profiles)))
            self.launch_next()

    def launch_next(self):
        if not self.launch_queue:
            return
        try:
            self.launch(self.launch_queue.pop(0))
        except (OSError, ValueError) as error:
            self.status.set(str(error))
        self.root.after(5000, self.launch_next)

    def handles(self, indices):
        pids = {p.pid for index in indices for p in find_processes(self.profiles[index])}
        return self.windows.handles(pids)

    def tile(self):
        handles = self.handles(range(len(self.profiles)))
        if not handles:
            self.status.set('Окна игры ещё не найдены.')
            return
        try:
            self.windows.tile(handles)
            self.status.set('Окна размещены. Полноэкранный режим переключается в настройках самой игры.')
        except OSError as error:
            messagebox.showerror('Окна', str(error))

    def close_game(self):
        handles = self.handles(self.selected())
        if handles and messagebox.askyesno('Закрыть игру', 'Отправить выбранным окнам обычную команду закрытия?'):
            for handle in handles:
                self.windows.api.PostMessageW(handle, 0x10, 0, 0)

    def command(self, command):
        for index in self.selected():
            if index in self.pending:
                continue
            profile = self.profiles[index]
            directory = Path(profile['exe']).parent / 'moonloader' / 'config'
            if not find_processes(profile) or lua_api.classify_status(directory)['state'] != 'ok':
                self.status.set(f"{profile['name']}: нет свежего ответа от MoonLoader")
                continue
            self.pending.add(index)
            def send(i=index, d=directory):
                try:
                    result = lua_api.send_command(d, command, legacy_fallback=False)
                    text = f"{self.profiles[i]['name']}: {'выполнено' if result['ok'] else 'не выполнено'} — {result['result']}"
                except Exception as error:
                    text = str(error)
                self.events.put((i, text))
            threading.Thread(target=send, daemon=True).start()

    def refresh(self):
        while not self.events.empty():
            index, text = self.events.get_nowait()
            self.pending.discard(index)
            self.status.set(text)
        for index, profile in enumerate(self.profiles):
            processes = find_processes(profile)
            memory = 0
            for process in processes:
                try:
                    memory += process.memory_info().rss
                except psutil.Error:
                    pass
            state = lua_api.classify_status(Path(profile['exe']).parent / 'moonloader' / 'config')
            data = state['data']
            status = 'не запущен'
            if processes:
                status = 'ожидание MoonLoader'
                if state['state'] == 'ok':
                    status = 'пауза' if data.get('paused') == '1' else data.get('nav_mode', 'готов')
                elif state['state'] == 'stale':
                    status = 'нет свежих данных'
            self.table.item(str(index), values=(profile['name'], ', '.join(str(p.pid) for p in processes),
                            round(memory/1048576), status, data.get('ores_timers_memory', '—')
                            if state['state'] == 'ok' and processes else '—', profile['exe']))
        self.root.after(1500, self.refresh)

    def quit(self):
        if messagebox.askyesno('Закрыть панель', 'Закрыть панель? Запущенные игры продолжат работать.'):
            self.root.destroy()


if __name__ == '__main__':
    if os.name != 'nt':
        raise SystemExit('Программа предназначена для Windows 10/11.')
    ctypes.windll.user32.SetProcessDPIAware()
    window = tk.Tk()
    Manager(window)
    window.mainloop()
