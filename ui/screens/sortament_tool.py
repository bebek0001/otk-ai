# -*- coding: utf-8 -*-
"""Экран пакетного подбора всех потенциально подходящих сортаментов."""
from __future__ import annotations

import datetime
import os
import threading
import customtkinter as ctk
from tkinter import filedialog, messagebox

from core import logger
from core.m3d_reader import read_m3d
from core.sortament_engine import find_candidates
from ui import thread_bridge


class SortamentScreen(ctk.CTkFrame):
    def __init__(self, master):
        super().__init__(master, fg_color="transparent")
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(4, weight=1)
        self.files = []
        self.rows = []
        self.busy = False
        self._build()

    def _build(self):
        ctk.CTkLabel(self, text="Обработка сортамента",
                     font=ctk.CTkFont(size=22, weight="bold")).grid(
                         row=0, column=0, sticky="w", padx=16, pady=(16, 4))
        ctk.CTkLabel(self, text="Добавьте модели M3D/A3D. Для геометрии используется точный габарит тел из КОМПАС-3D.",
                     text_color=("gray40", "#A7A7A7")).grid(row=1, column=0, sticky="w", padx=16, pady=(0, 10))
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.grid(row=2, column=0, sticky="ew", padx=12, pady=4)
        self.add_btn = ctk.CTkButton(bar, text="Добавить модели", command=self.add_files)
        self.add_btn.pack(side="left", padx=4)
        self.run_btn = ctk.CTkButton(bar, text="Подобрать сортаменты", command=self.run,
                                     fg_color="#2E7D32", hover_color="#1B5E20")
        self.run_btn.pack(side="left", padx=4)
        self.export_btn = ctk.CTkButton(bar, text="Экспорт в Excel", command=self.export,
                                        state="disabled")
        self.export_btn.pack(side="left", padx=4)
        self.clear_btn = ctk.CTkButton(bar, text="Очистить", command=self.clear,
                                       fg_color=("gray80", "gray25"), text_color=("gray10", "gray90"))
        self.clear_btn.pack(side="left", padx=4)
        self.status = ctk.CTkLabel(bar, text="Файлов: 0", anchor="e")
        self.status.pack(side="right", padx=8)
        self.progress = ctk.CTkProgressBar(self, height=6)
        self.progress.grid(row=3, column=0, sticky="new", padx=16, pady=4)
        self.progress.set(0)
        self.output = ctk.CTkTextbox(self, wrap="none",
                                     font=ctk.CTkFont(family="Consolas", size=11))
        self.output.grid(row=4, column=0, sticky="nsew", padx=12, pady=8)
        self.output.insert("1.0", "Выберите несколько файлов .m3d/.a3d и нажмите «Подобрать сортаменты».")
        self.output.configure(state="disabled")

    def _show(self, text):
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.insert("1.0", text)
        self.output.configure(state="disabled")

    def add_files(self):
        paths = filedialog.askopenfilenames(title="Выберите модели КОМПАС",
            filetypes=[("Модели КОМПАС", "*.m3d *.a3d"), ("Все файлы", "*.*")])
        for path in paths:
            if path not in self.files:
                self.files.append(path)
        self.status.configure(text=f"Файлов: {len(self.files)}")

    def clear(self):
        if self.busy:
            return
        self.files, self.rows = [], []
        self.progress.set(0)
        self.status.configure(text="Файлов: 0")
        self.export_btn.configure(state="disabled")
        self._show("Список очищен.")

    def run(self):
        if self.busy:
            return
        if not self.files:
            messagebox.showwarning("Нет файлов", "Сначала добавьте модели M3D/A3D.")
            return
        self.busy = True
        self.rows = []
        for button in (self.add_btn, self.run_btn, self.clear_btn, self.export_btn):
            button.configure(state="disabled")
        threading.Thread(target=self._worker, args=(list(self.files),), daemon=True).start()

    def _worker(self, files):
        from integrations.kompas.client import KompasWorker
        results = []
        worker = KompasWorker()
        try:
            detected = worker.detect()
            installed = bool(detected.get("installed"))
            for index, path in enumerate(files):
                try:
                    info = read_m3d(path)
                    if not info:
                        results.append(self._error_row(path, "Не удалось прочитать свойства M3D"))
                        continue
                    response = worker.body(path) if installed else {}
                    dims = response.get("dims") if response.get("exact") else None
                    if not dims:
                        results.append({
                            "file": os.path.basename(path), "drawing_no": info.drawing_no,
                            "part_name": info.part_name, "material": info.material,
                            "dims": "", "kind": "—", "sortament": "—", "gost": "—",
                            "size": "—", "length_mm": "", "mass_kg": "",
                            "status": "Нет точного габарита",
                            "note": response.get("error") or "Нужен установленный КОМПАС-3D и точный GetGabarit только по телам",
                        })
                    else:
                        candidates = find_candidates(dims, info.density)
                        if not candidates:
                            results.append({
                                "file": os.path.basename(path), "drawing_no": info.drawing_no,
                                "part_name": info.part_name, "material": info.material,
                                "dims": " × ".join(f"{float(x):g}" for x in dims),
                                "kind": "—", "sortament": "—", "gost": "—", "size": "—",
                                "length_mm": "", "mass_kg": "", "status": "Совпадений нет",
                                "note": "По габаритам не найдено сечений из встроенного каталога",
                            })
                        for candidate in candidates:
                            results.append({
                                "file": os.path.basename(path), "drawing_no": info.drawing_no,
                                "part_name": info.part_name, "material": info.material,
                                "dims": " × ".join(f"{float(x):g}" for x in dims),
                                "kind": candidate.kind, "sortament": candidate.sortament,
                                "gost": candidate.gost, "size": candidate.size,
                                "length_mm": candidate.length_mm,
                                "mass_kg": candidate.blank_mass_kg,
                                "status": candidate.status, "note": candidate.note,
                            })
                except Exception as exc:
                    logger.error(f"Подбор сортамента {path}: {exc}")
                    results.append(self._error_row(path, str(exc)))
                thread_bridge.post(self.status.configure, {"text": f"Обработано {index + 1} из {len(files)}"})
                thread_bridge.post(self.progress.set, (index + 1) / len(files))
        finally:
            worker.close()
        thread_bridge.post(self._finish, results)

    @staticmethod
    def _error_row(path, error):
        return {"file": os.path.basename(path), "drawing_no": "", "part_name": "",
                "material": "", "dims": "", "kind": "—", "sortament": "—",
                "gost": "—", "size": "—", "length_mm": "", "mass_kg": "",
                "status": "Ошибка", "note": error}

    def _finish(self, results):
        self.rows = results
        headers = ["Файл", "Обозначение", "Наименование", "Материал", "Габарит, мм",
                   "Тип проката", "Сортамент", "ГОСТ", "Размер заготовки",
                   "Длина, мм", "Масса, кг", "Статус", "Примечание"]
        lines = [" | ".join(headers)]
        for row in results:
            lines.append(" | ".join(str(row.get(key, "")) for key in
                ("file", "drawing_no", "part_name", "material", "dims", "kind",
                 "sortament", "gost", "size", "length_mm", "mass_kg", "status", "note")))
        self._show("\n".join(lines))
        self.busy = False
        for button in (self.add_btn, self.run_btn, self.clear_btn):
            button.configure(state="normal")
        self.export_btn.configure(state="normal" if results else "disabled")
        self.status.configure(text=f"Готово: {len(results)} строк")

    def export(self):
        if not self.rows:
            return
        path = filedialog.asksaveasfilename(title="Сохранить подбор сортамента",
            defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")],
            initialfile=f"OTK_сортамент_{datetime.datetime.now():%Y-%m-%d_%H-%M}.xlsx")
        if not path:
            return
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
            from openpyxl.utils import get_column_letter
            fields = [
                ("Файл", "file"), ("Обозначение", "drawing_no"), ("Наименование", "part_name"),
                ("Материал", "material"), ("Габарит, мм", "dims"), ("Тип проката", "kind"),
                ("Сортамент", "sortament"), ("ГОСТ", "gost"), ("Размер заготовки", "size"),
                ("Длина, мм", "length_mm"), ("Масса, кг", "mass_kg"),
                ("Статус", "status"), ("Примечание", "note")]
            book = Workbook()
            sheet = book.active
            sheet.title = "Подбор сортамента"
            sheet.append([x[0] for x in fields])
            for row in self.rows:
                sheet.append([row.get(x[1], "") for x in fields])
            for cell in sheet[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="263746")
                cell.alignment = Alignment(wrap_text=True, vertical="center")
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
            for col in sheet.columns:
                letter = get_column_letter(col[0].column)
                width = min(55, max(12, max(len(str(c.value or "")) for c in col) + 2))
                sheet.column_dimensions[letter].width = width
            book.save(path)
            messagebox.showinfo("Экспорт завершён", f"Сохранено строк: {len(self.rows)}\n{path}")
        except Exception as exc:
            messagebox.showerror("Ошибка экспорта", str(exc))
