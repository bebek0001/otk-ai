# -*- coding: utf-8 -*-
"""Пакетный мультимодальный анализ M3D/STEP с Claude или OpenAI."""

from __future__ import annotations

import io
import os
import queue
import sys
import threading
from tkinter import filedialog, messagebox

import customtkinter as ctk

from core import drawing_db, logger, settings
from core.assistant import store
from core.technologist_ai.analysis import analyze_one
from core.technologist_ai.export import export_csv, export_xlsx
from core.technologist_ai.providers import DEFAULT_MODELS, check_connection

_CARD = ("gray94", "#17191d")
_MUTED = ("gray40", "#9aa3ad")
_STATUS_COLOR = {
    "нормативно подтверждено": "#2e8b57", "рекомендация ИИ": "#b8860b",
    "проверить": "#c77924", "недостаточно данных": "#b44b4b",
    "подтверждено технологом": "#2e8b57",
}
_MAX_FILES = 100


class AIAssistantScreen(ctk.CTkFrame):
    def __init__(self, master):
        super().__init__(master, fg_color="transparent")
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)
        self._files: list[str] = []
        self._queue_labels: dict[str, object] = {}
        self._results: list[dict] = []
        self._cards: dict[str, dict] = {}
        self._busy = False
        self._ui_queue: queue.Queue = queue.Queue()
        self._poll_job = None
        self._provider = ctk.StringVar(value=self._saved_provider())
        self._model = ctk.StringVar(value=self._saved_model())
        self._build_ui()
        self._refresh_queue()
        self._poll()

    @staticmethod
    def _saved_provider() -> str:
        return "Claude" if settings.load_settings().get("vision_engine") == "claude" else "OpenAI"

    @staticmethod
    def _saved_model() -> str:
        s = settings.load_settings()
        if s.get("vision_engine") == "claude":
            return s.get("ai_model_claude", DEFAULT_MODELS["claude"])
        return s.get("ai_model", DEFAULT_MODELS["openai"])

    def _build_ui(self):
        self._build_header()
        self._build_upload()
        self._build_controls()
        self._build_results()

    def _build_header(self):
        top = ctk.CTkFrame(self, corner_radius=14, fg_color=_CARD)
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        top.grid_columnconfigure(3, weight=1)
        ctk.CTkLabel(top, text="ИИ Ассистент", font=ctk.CTkFont(size=19, weight="bold")
                     ).grid(row=0, column=0, sticky="w", padx=16, pady=12)
        self.provider_menu = ctk.CTkOptionMenu(top, values=["OpenAI", "Claude"],
                                               variable=self._provider, width=120,
                                               command=self._provider_changed)
        self.provider_menu.grid(row=0, column=1, padx=6, pady=10)
        self.model_entry = ctk.CTkEntry(top, textvariable=self._model, width=210,
                                        placeholder_text="ID модели")
        self.model_entry.grid(row=0, column=2, padx=6, pady=10)
        self.model_entry.bind("<FocusOut>", lambda _e: self._save_provider_settings())
        self.lbl_api = ctk.CTkLabel(top, text=self._key_status(), text_color=_MUTED)
        self.lbl_api.grid(row=0, column=3, sticky="w", padx=10)
        ctk.CTkButton(top, text="Проверить API", width=120, height=32,
                      command=self._check_api).grid(row=0, column=4, padx=(4, 8), pady=8)
        stats = len(drawing_db.get_all_etalons_readonly()) + len(store.load_technologist_solutions())
        self.lbl_examples = ctk.CTkLabel(top, text=f"Эталоны и решения: {stats}", text_color=_MUTED)
        self.lbl_examples.grid(row=0, column=5, padx=(8, 14))

    def _key_status(self) -> str:
        key = "ANTHROPIC_API_KEY" if self._provider.get() == "Claude" else "OPENAI_API_KEY"
        return "Ключ задан" if os.environ.get(key) else "Ключ не найден"

    def _provider_changed(self, _value=None):
        provider = "claude" if self._provider.get() == "Claude" else "openai"
        saved = settings.load_settings()
        key = "ai_model_claude" if provider == "claude" else "ai_model"
        default = DEFAULT_MODELS[provider]
        self._model.set(saved.get(key) or default)
        self.lbl_api.configure(text=self._key_status())
        self._save_provider_settings()

    def _save_provider_settings(self):
        if self._busy:
            return
        provider = "claude" if self._provider.get() == "Claude" else "openai"
        data = settings.load_settings()
        data["vision_engine"] = provider
        data["ai_model_claude" if provider == "claude" else "ai_model"] = self._model.get().strip()
        settings.save_settings(data)

    def _build_upload(self):
        box = ctk.CTkFrame(self, corner_radius=14, fg_color=_CARD)
        box.grid(row=1, column=0, sticky="ew", padx=12, pady=6)
        box.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(box, text="Комплект деталей", font=ctk.CTkFont(size=15, weight="bold")
                     ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 4))
        bar = ctk.CTkFrame(box, fg_color="transparent")
        bar.grid(row=0, column=1, sticky="e", padx=10, pady=6)
        self.btn_add = ctk.CTkButton(bar, text="Добавить файлы", width=130, command=self._choose_files)
        self.btn_add.pack(side="left", padx=4)
        self.btn_clear = ctk.CTkButton(bar, text="Очистить список", width=125,
                                       fg_color=("gray80", "#383c43"), command=self._clear_files)
        self.btn_clear.pack(side="left", padx=4)
        self.drop_area = ctk.CTkFrame(box, corner_radius=10, fg_color=("gray91", "#20242a"), height=50)
        self.drop_area.grid(row=1, column=0, columnspan=2, sticky="ew", padx=12, pady=(0, 6))
        self.drop_area.grid_propagate(False)
        ctk.CTkLabel(self.drop_area, text="Перетащите сюда M3D / A3D / STEP или выберите файлы выше",
                     text_color=_MUTED).pack(expand=True)
        try:
            from tkinterdnd2 import DND_FILES
            self.drop_area.drop_target_register(DND_FILES)
            self.drop_area.dnd_bind("<<Drop>>", self._on_drop)
        except Exception:
            ctk.CTkLabel(box, text="Drag-and-drop недоступен: используйте кнопку выбора файлов.",
                         text_color=_MUTED).grid(row=2, column=0, columnspan=2, sticky="w", padx=16, pady=(0, 6))
        self.queue_frame = ctk.CTkScrollableFrame(box, height=92, fg_color="transparent")
        self.queue_frame.grid(row=3, column=0, columnspan=2, sticky="ew", padx=8, pady=(0, 8))
        self.queue_frame.grid_columnconfigure(0, weight=1)

    def _build_controls(self):
        box = ctk.CTkFrame(self, corner_radius=14, fg_color=_CARD)
        box.grid(row=2, column=0, sticky="ew", padx=12, pady=6)
        box.grid_columnconfigure(0, weight=1)
        toggles = ctk.CTkFrame(box, fg_color="transparent")
        toggles.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 0))
        self.options = {}
        labels = [
            ("use_etalon", "База эталонов"), ("use_gost", "ГОСТы"),
            ("use_visual", "Визуальный анализ"), ("use_geometry", "Геометрия"),
            ("use_confirmed", "Подтверждённые решения"),
        ]
        for i, (key, title) in enumerate(labels):
            var = ctk.BooleanVar(value=True)
            self.options[key] = var
            ctk.CTkCheckBox(toggles, text=title, variable=var).grid(row=0, column=i, padx=8, pady=4, sticky="w")
        controls = ctk.CTkFrame(box, fg_color="transparent")
        controls.grid(row=1, column=0, sticky="ew", padx=12, pady=(2, 8))
        ctk.CTkLabel(controls, text="Лимит партии, токенов:", text_color=_MUTED).pack(side="left", padx=(0, 6))
        self.token_budget = ctk.CTkEntry(controls, width=92)
        self.token_budget.insert(0, "100000")
        self.token_budget.pack(side="left", padx=(0, 12))
        self.btn_run = ctk.CTkButton(controls, text="Начать анализ", width=142, command=self._start)
        self.btn_run.pack(side="left", padx=4)
        self.progress = ctk.CTkProgressBar(controls, width=220)
        self.progress.set(0)
        self.progress.pack(side="left", padx=12)
        self.lbl_progress = ctk.CTkLabel(controls, text="Ожидает файлы", text_color=_MUTED)
        self.lbl_progress.pack(side="left", padx=4)
        self.lbl_usage = ctk.CTkLabel(controls, text="Токены: 0", text_color=_MUTED)
        self.lbl_usage.pack(side="right", padx=8)
        self.btn_xlsx = ctk.CTkButton(controls, text="Excel", width=75, state="disabled", command=self._export_xlsx)
        self.btn_xlsx.pack(side="right", padx=4)
        self.btn_csv = ctk.CTkButton(controls, text="CSV", width=70, state="disabled", command=self._export_csv)
        self.btn_csv.pack(side="right", padx=4)

    def _build_results(self):
        box = ctk.CTkFrame(self, corner_radius=14, fg_color=_CARD)
        box.grid(row=3, column=0, sticky="nsew", padx=12, pady=(6, 12))
        box.grid_columnconfigure(0, weight=1)
        box.grid_rowconfigure(1, weight=1)
        ctk.CTkLabel(box, text="Технологические рекомендации", font=ctk.CTkFont(size=15, weight="bold")
                     ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 4))
        self.results_frame = ctk.CTkScrollableFrame(box, fg_color="transparent")
        self.results_frame.grid(row=1, column=0, sticky="nsew", padx=6, pady=(0, 8))
        self.results_frame.grid_columnconfigure(0, weight=1)

    def _on_drop(self, event):
        try:
            paths = self.tk.splitlist(event.data)
        except Exception:
            paths = [event.data]
        self._add_files(paths)

    def _choose_files(self):
        paths = filedialog.askopenfilenames(
            title="Выберите M3D или STEP", filetypes=[("M3D / STEP", "*.m3d *.a3d *.step *.stp"),
                                                       ("Все файлы", "*.*")])
        self._add_files(paths)

    def _add_files(self, paths):
        if self._busy:
            return
        allowed = {".m3d", ".a3d", ".step", ".stp"}
        for path in paths:
            path = os.path.abspath(str(path).strip().strip("{}"))
            if not os.path.isfile(path) or os.path.splitext(path)[1].lower() not in allowed:
                continue
            if path not in self._files and len(self._files) < _MAX_FILES:
                self._files.append(path)
        if len(self._files) >= _MAX_FILES:
            self.lbl_progress.configure(text=f"Достигнут предел партии: {_MAX_FILES} файлов")
        self._refresh_queue()

    def _remove_file(self, path):
        if self._busy:
            return
        self._files = [p for p in self._files if p != path]
        self._refresh_queue()

    def _clear_files(self):
        if not self._busy:
            self._files.clear()
            self._refresh_queue()

    def _refresh_queue(self):
        for w in self.queue_frame.winfo_children():
            w.destroy()
        ctk.CTkLabel(self.queue_frame, text=f"Файлов в партии: {len(self._files)}", text_color=_MUTED
                     ).grid(row=0, column=0, sticky="w", padx=8, pady=(4, 2))
        for i, path in enumerate(self._files, start=1):
            row = ctk.CTkFrame(self.queue_frame, fg_color="transparent")
            row.grid(row=i, column=0, sticky="ew", padx=4, pady=1)
            row.grid_columnconfigure(0, weight=1)
            label = ctk.CTkLabel(row, text=f"{os.path.basename(path)}  ·  В очереди", anchor="w")
            label.grid(row=0, column=0, sticky="ew", padx=6)
            self._queue_labels[path] = label
            ctk.CTkButton(row, text="×", width=28, height=24, fg_color=("gray80", "#383c43"),
                          command=lambda p=path: self._remove_file(p)).grid(row=0, column=1, padx=4)

    def _start(self):
        if self._busy:
            return
        if not self._files:
            messagebox.showinfo("ИИ Ассистент", "Добавьте хотя бы один M3D или STEP-файл.")
            return
        provider = "claude" if self._provider.get() == "Claude" else "openai"
        key_name = "ANTHROPIC_API_KEY" if provider == "claude" else "OPENAI_API_KEY"
        if not os.environ.get(key_name):
            messagebox.showwarning("ИИ Ассистент", f"Не задан {key_name}. Добавьте ключ в локальный .env и перезапустите приложение.")
            return
        try:
            budget = int(self.token_budget.get())
            if not 1000 <= budget <= 5_000_000:
                raise ValueError
        except ValueError:
            messagebox.showwarning("ИИ Ассистент", "Лимит партии должен быть от 1 000 до 5 000 000 токенов.")
            return
        self._save_provider_settings()
        self._busy = True
        self._results.clear()
        self._render_results()
        self.btn_run.configure(state="disabled", text="Обработка...")
        self.btn_add.configure(state="disabled")
        self.btn_clear.configure(state="disabled")
        self.progress.set(0)
        self.lbl_progress.configure(text=f"Подготовка партии из {len(self._files)} файлов")
        opts = {k: v.get() for k, v in self.options.items()}
        opts["max_output_tokens"] = 1800
        threading.Thread(target=self._batch_worker,
                         args=(list(self._files), provider, self._model.get().strip(), opts, budget),
                         daemon=True).start()

    def _batch_worker(self, paths, provider, model, options, budget):
        worker = None
        if sys.platform == "win32" and any(os.path.splitext(p)[1].lower() in (".m3d", ".a3d") for p in paths):
            try:
                from integrations.kompas.client import KompasWorker
                worker = KompasWorker()
            except Exception as e:
                logger.warn(f"Тех. ИИ: COM-воркер недоступен, останутся свойства и миниатюра M3D: {e}")
        tokens_used = 0
        reserved_tokens = 0
        try:
            for i, path in enumerate(paths):
                self._ui_queue.put(("progress", (i, len(paths), os.path.basename(path), tokens_used)))
                row = analyze_one(path, provider, model, options, worker=worker,
                                  token_budget=budget, tokens_used=reserved_tokens)
                usage = row.get("_usage", {})
                tokens_used += int(usage.get("input_tokens", 0) or 0) + int(usage.get("output_tokens", 0) or 0)
                reserved_tokens += int(row.get("_estimated_input_tokens", 0) or 0)
                self._ui_queue.put(("result", row))
                self._ui_queue.put(("progress", (i + 1, len(paths), os.path.basename(path), tokens_used)))
        finally:
            if worker:
                worker.close()
            self._ui_queue.put(("done", tokens_used))

    def _poll(self):
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "progress":
                    i, total, name, used = payload
                    self.progress.set(i / max(total, 1))
                    self.lbl_progress.configure(text=f"{i}/{total} · {name}")
                    self.lbl_usage.configure(text=f"Токены по API: {used}")
                    for ix, path in enumerate(self._files):
                        label = self._queue_labels.get(path)
                        if label:
                            suffix = "Готово" if ix < i else ("В обработке" if ix == i and i < total else "В очереди")
                            label.configure(text=f"{os.path.basename(path)}  ·  {suffix}")
                elif kind == "result":
                    self._results.append(payload)
                    label = self._queue_labels.get(payload.get("_source_file"))
                    if label:
                        label.configure(text=f"{payload.get('file_name')}  ·  {payload.get('recommendation_status')}")
                    self._render_results()
                elif kind == "done":
                    self._busy = False
                    self.btn_run.configure(state="normal", text="Начать анализ")
                    self.btn_add.configure(state="normal")
                    self.btn_clear.configure(state="normal")
                    self.lbl_progress.configure(text=f"Готово: {len(self._results)} результатов")
                    self._render_results()
                    state = "normal" if self._results else "disabled"
                    self.btn_xlsx.configure(state=state)
                    self.btn_csv.configure(state=state)
                    self.lbl_usage.configure(text=f"Токены по API: {payload}")
                elif kind == "api":
                    self._poll_api_event(payload)
        except queue.Empty:
            pass
        except Exception as e:  # noqa: BLE001
            logger.error(f"ИИ Ассистент: ошибка обновления интерфейса: {e}")
        try:
            self._poll_job = self.after(120, self._poll)
        except Exception:
            self._poll_job = None

    def _render_results(self):
        for w in self.results_frame.winfo_children():
            w.destroy()
        self._cards.clear()
        if not self._results:
            ctk.CTkLabel(self.results_frame, text="Результаты анализа появятся здесь.", text_color=_MUTED
                         ).grid(row=0, column=0, sticky="w", padx=12, pady=12)
            return
        columns = [
            ("Деталь", 2), ("Заготовка", 1), ("Сортамент / ГОСТ", 1),
            ("Размеры, мм", 2), ("Масса, кг", 1), ("Уверенность", 1), ("Статус", 1),
        ]
        table = ctk.CTkFrame(self.results_frame, corner_radius=8, fg_color=("gray91", "#20242a"))
        table.grid(row=0, column=0, sticky="ew", padx=6, pady=(4, 8))
        for col, (_, weight) in enumerate(columns):
            table.grid_columnconfigure(col, weight=weight, uniform="recommendation_table")
        for col, (title, _) in enumerate(columns):
            ctk.CTkLabel(table, text=title, font=ctk.CTkFont(size=11, weight="bold"),
                         anchor="w").grid(row=0, column=col, sticky="ew", padx=6, pady=(7, 4))
        for row_idx, result in enumerate(self._results, start=1):
            dims = self._dims_text(result.get("blank_dimensions") or result.get("stock_dimensions")) or "—"
            mass = self._mass_text(result.get("blank_mass")) or "—"
            values = (
                f"{result.get('drawing_number') or '—'} · {result.get('file_name') or '—'}",
                result.get("stock_type") or "—",
                result.get("stock_standard") or result.get("stock_profile") or "—",
                dims,
                mass,
                f"{float(result.get('confidence') or 0):.0%}",
                result.get("recommendation_status") or "недостаточно данных",
            )
            for col, value in enumerate(values):
                ctk.CTkLabel(table, text=str(value), anchor="w", justify="left",
                             wraplength=230 if col in (0, 2, 3) else 150,
                             text_color=_STATUS_COLOR.get(value, None) if col == 6 else None
                             ).grid(row=row_idx, column=col, sticky="ew", padx=6, pady=4)
            if row_idx < len(self._results):
                ctk.CTkFrame(table, height=1, fg_color=("gray80", "#343a42")).grid(
                    row=row_idx, column=0, columnspan=len(columns), sticky="sew", pady=(0, 0))
        for i, result in enumerate(self._results):
            card = self._render_result_card(i, result)
            card.grid(row=i + 1, column=0, sticky="ew", padx=6, pady=5)
            card.grid_columnconfigure(1, weight=1)

    def _render_result_card(self, index, result):
        card = ctk.CTkFrame(self.results_frame, corner_radius=12, fg_color=("gray97", "#1c2026"),
                            border_width=1, border_color=("gray82", "#303842"))
        card.grid_columnconfigure(1, weight=1)
        status = result.get("recommendation_status", "недостаточно данных")
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=(8, 4))
        head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(head, text=f"{result.get('drawing_number') or '—'}  ·  {result.get('file_name')}",
                     anchor="w", font=ctk.CTkFont(size=14, weight="bold")).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(head, text=status, text_color=_STATUS_COLOR.get(status, _MUTED)
                     ).grid(row=0, column=1, padx=8)
        thumb = ctk.CTkLabel(card, text="Нет вида", width=150, height=115, text_color=_MUTED)
        thumb.grid(row=1, column=0, rowspan=5, padx=(10, 8), pady=4, sticky="n")
        images = result.get("_images") or []
        labels = (result.get("_input_facts") or {}).get("image_labels", [])
        if images:
            try:
                from PIL import Image
                source_img = Image.open(io.BytesIO(images[-1] if len(images) > 1 else images[0])).convert("RGB")
                display = ctk.CTkImage(source_img, size=(150, 112))
                thumb.configure(image=display, text="")
                thumb.image = display
                if len(images) > 1:
                    ctk.CTkButton(card, text="Все виды", width=100, height=25,
                                  command=lambda r=result: self._show_views(r)).grid(row=6, column=0, padx=8, pady=(0, 8))
                else:
                    thumb.bind("<Button-1>", lambda _e, r=result: self._show_views(r))
            except Exception as e:
                logger.warn(f"ИИ Ассистент: превью не показано: {e}")
        facts = result.get("_input_facts") or {}
        warnings = facts.get("warnings", [])
        ctk.CTkLabel(card, text=("Виды: " + ", ".join(labels)) if labels else (warnings[0] if warnings else ""),
                     text_color=_MUTED, wraplength=175, justify="left").grid(row=5, column=0, padx=8, sticky="nw")

        panel = ctk.CTkFrame(card, fg_color="transparent")
        panel.grid(row=1, column=1, sticky="ew", padx=(0, 10), pady=2)
        for c in range(4):
            panel.grid_columnconfigure(c, weight=1)
        state = {}
        fields = [
            ("Тип заготовки", "stock_type", result.get("stock_type") or ""),
            ("Профиль", "stock_profile", result.get("stock_profile") or ""),
            ("Сортамент / ГОСТ", "stock_standard", result.get("stock_standard") or ""),
            ("Размеры заготовки, мм", "stock_dimensions_text", self._dims_text(result.get("stock_dimensions"))),
            ("Масса заготовки, кг", "blank_mass_text", self._mass_text(result.get("blank_mass"))),
        ]
        for j, (label, key, initial) in enumerate(fields):
            r, c = divmod(j, 3)
            holder = ctk.CTkFrame(panel, fg_color="transparent")
            holder.grid(row=r, column=c, sticky="ew", padx=3, pady=2)
            ctk.CTkLabel(holder, text=label, anchor="w", text_color=_MUTED,
                         font=ctk.CTkFont(size=10)).pack(anchor="w")
            ent = ctk.CTkEntry(holder, height=28)
            ent.insert(0, str(initial))
            ent.pack(fill="x")
            if self._busy:
                ent.configure(state="disabled")
            state[key] = ent
        summary = (f"Форма: {result.get('detected_geometry') or 'не определена'} · "
                   f"Материал: {result.get('material_mark') or 'неизвестен'} · "
                   f"Масса детали: {self._mass_text(result.get('part_mass'))} кг · "
                   f"Уверенность ИИ: {float(result.get('confidence') or 0):.0%}")
        ctk.CTkLabel(panel, text=summary, anchor="w", text_color=_MUTED, wraplength=850
                     ).grid(row=2, column=0, columnspan=3, sticky="ew", padx=4, pady=(4, 2))
        reasoning = result.get("reasoning") or result.get("_error") or "" 
        ctk.CTkLabel(panel, text=reasoning, anchor="w", justify="left", wraplength=850
                     ).grid(row=3, column=0, columnspan=3, sticky="ew", padx=4, pady=2)
        info = []
        if result.get("gost_references"):
            info.append("ГОСТ: " + "; ".join(f"{x.get('standard')} · {x.get('source_file')} стр. {x.get('source_page') or '?'}"
                                             for x in result["gost_references"]))
        if result.get("reference_examples"):
            info.append("Эталоны: " + "; ".join(
                f"{x.get('part_name') or 'деталь'} {x.get('drawing_number') or ''} [{x.get('source')}]"
                for x in result["reference_examples"][:3]))
        uncertainties = result.get("uncertainties") or []
        if uncertainties:
            info.append("Нужно проверить: " + "; ".join(uncertainties))
        ctk.CTkLabel(panel, text="\n".join(info), anchor="w", justify="left", wraplength=850,
                     text_color=_MUTED).grid(row=4, column=0, columnspan=3, sticky="ew", padx=4, pady=(2, 5))
        buttons = ctk.CTkFrame(panel, fg_color="transparent")
        buttons.grid(row=5, column=0, columnspan=3, sticky="ew", padx=2, pady=(0, 5))
        confirmed = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(buttons, text="Проверено технологом", variable=confirmed).pack(side="left", padx=4)
        ctk.CTkButton(buttons, text="Сохранить подтверждённое решение", width=240, height=30,
                      state="disabled" if self._busy else "normal",
                      command=lambda r=result, s=state, v=confirmed: self._save_solution(r, s, v)
                      ).pack(side="left", padx=6)
        state["confirmed"] = confirmed
        self._cards[result.get("_source_file", str(index))] = state
        return card

    @staticmethod
    def _dims_text(dims):
        return "; ".join(f"{d.get('name')}={d.get('value')} {d.get('unit')}" for d in dims or [])

    @staticmethod
    def _mass_text(mass):
        if not isinstance(mass, dict) or mass.get("value") is None:
            return ""
        return str(mass["value"])

    def _edited(self, result, state):
        return {key: widget.get().strip() for key, widget in state.items()
                if key in ("stock_type", "stock_profile", "stock_standard", "stock_dimensions_text", "blank_mass_text")}

    def _save_solution(self, result, state, confirmed):
        if not confirmed.get():
            messagebox.showinfo("ИИ Ассистент", "Сначала отметьте, что решение проверено технологом.")
            return
        edit = self._edited(result, state)
        if not edit.get("stock_type") or not (edit.get("stock_dimensions_text") or edit.get("stock_profile")):
            messagebox.showwarning("ИИ Ассистент", "Укажите тип заготовки и профиль или её размеры.")
            return
        recommendation = {k: v for k, v in result.items() if not k.startswith("_")}
        recommendation.update({"stock_type": edit["stock_type"], "stock_profile": edit["stock_profile"],
                               "stock_standard": edit["stock_standard"],
                               "edited_stock_dimensions": edit["stock_dimensions_text"],
                               "edited_blank_mass_kg": edit["blank_mass_text"],
                               "recommendation_status": "подтверждено технологом"})
        try:
            store.add_technologist_solution({
                "drawing_number": result.get("drawing_number"), "part_name": result.get("file_name"),
                "material_mark": result.get("material_mark"), "recommendation": recommendation,
                "source_file": result.get("_source_file"),
                "geometry": (result.get("_input_facts") or {}).get("geometry", {}),
                "image_sources": (result.get("_input_facts") or {}).get("image_labels", []),
                "provider": result.get("_usage", {}).get("provider", ""),
            })
            result["_confirmed"] = True
            result["recommendation_status"] = "подтверждено технологом"
            state["confirmed"].set(False)
            self.lbl_examples.configure(text=f"Эталоны и решения: {len(drawing_db.get_all_etalons_readonly()) + len(store.load_technologist_solutions())}")
            messagebox.showinfo("ИИ Ассистент", "Подтверждённое решение сохранено в локальную базу знаний.")
        except Exception as e:  # noqa: BLE001
            logger.error(f"Тех. ИИ: решение не сохранено: {e}")
            messagebox.showerror("ИИ Ассистент", f"Не удалось сохранить решение: {e}")

    def _show_views(self, result):
        images = result.get("_images") or []
        labels = (result.get("_input_facts") or {}).get("image_labels", [])
        if not images:
            return
        win = ctk.CTkToplevel(self)
        win.title(f"Виды детали — {result.get('file_name', '')}")
        win.geometry("980x760")
        for i in range(2):
            win.grid_columnconfigure(i, weight=1)
            win.grid_rowconfigure(i, weight=1)
        for i, data in enumerate(images[:4]):
            try:
                from PIL import Image
                img = Image.open(io.BytesIO(data)).convert("RGB")
                display = ctk.CTkImage(img, size=(460, 340))
                box = ctk.CTkFrame(win)
                box.grid(row=i // 2, column=i % 2, sticky="nsew", padx=8, pady=8)
                ctk.CTkLabel(box, text=labels[i] if i < len(labels) else f"Вид {i+1}").pack(pady=(6, 2))
                lbl = ctk.CTkLabel(box, image=display, text="")
                lbl.image = display
                lbl.pack(expand=True, padx=6, pady=6)
            except Exception as e:
                logger.warn(f"Тех. ИИ: изображение не открыто: {e}")

    def _collect_edits(self):
        return {path: self._edited(result, self._cards[path])
                for result in self._results
                if (path := result.get("_source_file")) in self._cards}

    def _export_xlsx(self):
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", initialfile="технологические_рекомендации.xlsx",
                                            filetypes=[("Excel", "*.xlsx")])
        if path:
            try:
                export_xlsx(path, self._results, self._collect_edits())
                messagebox.showinfo("Экспорт", f"Сохранено: {path}")
            except Exception as e:
                messagebox.showerror("Экспорт", str(e))

    def _export_csv(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv", initialfile="технологические_рекомендации.csv",
                                            filetypes=[("CSV", "*.csv")])
        if path:
            try:
                export_csv(path, self._results, self._collect_edits())
                messagebox.showinfo("Экспорт", f"Сохранено: {path}")
            except Exception as e:
                messagebox.showerror("Экспорт", str(e))

    def _check_api(self):
        if self._busy:
            return
        provider = "claude" if self._provider.get() == "Claude" else "openai"
        model = self._model.get().strip()
        self.lbl_api.configure(text="Проверка…")

        def run():
            try:
                usage = check_connection(provider, model)
                msg = f"API доступен · {usage['input_tokens']}+{usage['output_tokens']} токенов"
                color = "#2e8b57"
            except Exception as e:  # noqa: BLE001
                msg, color = str(e), "#b44b4b"
            self._ui_queue.put(("api", (msg, color)))
        threading.Thread(target=run, daemon=True).start()

    def _poll_api_event(self, payload):
        self.lbl_api.configure(text=payload[0], text_color=payload[1])

    def destroy(self):
        if self._poll_job is not None:
            try:
                self.after_cancel(self._poll_job)
            except Exception:
                pass
        super().destroy()
