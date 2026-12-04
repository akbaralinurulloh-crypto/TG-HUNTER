"""Izoh yozish + ikki qatlamli tekshiruv (kod validatorlari, so'ng LLM validator). Q1/Q2/Q3."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Sequence

from app.config import AppConfig, CaptionTriggerCfg
from app.llm.base import LLMClient, LLMError
from app.llm.prompts import load_prompt
from app.pipeline.validators import HADITH_KEYWORD, _norm, caption_problems, verdict_problems


@dataclass
class CaptionResult:
    ok: bool
    caption: str = ""
    reason: str | None = None  # rad etilganda: hadis_validator | fact_validator | caption_failed | llm_error
    attempts: int = 0
    problems: list[str] = field(default_factory=list)


def _reason(problems: list[str]) -> str:
    if HADITH_KEYWORD in problems:
        return "hadis_validator"
    if "unsupported_claim" in problems or "unsupported_number" in problems:
        return "fact_validator"
    return "caption_failed"


def match_caption_triggers(source_text: str, triggers: Sequence[CaptionTriggerCfg]) -> list[CaptionTriggerCfg]:
    """Manba matnida uchragan triggerlarni qaytaradi (lotin/kirill, apostrof normalizatsiyasi bilan)."""
    if not source_text or not triggers:
        return []
    low = _norm(source_text)
    matched: list[CaptionTriggerCfg] = []
    for t in triggers:
        if any(_norm(kw) in low for kw in t.keywords if kw.strip()):
            matched.append(t)
    return matched


def format_trigger_instructions(source_text: str, triggers: Sequence[CaptionTriggerCfg]) -> str:
    """Captioner promptiga matn va vizual triggerlar ro'yxatini tayyorlaydi."""
    if not triggers:
        return ""
    lines: list[str] = []
    matched = match_caption_triggers(source_text, triggers)
    if matched:
        lines.append("Matndan aniqlangan triggerlar (kadrga mos kelsa albatta shu iboradan foydalaning):")
        for t in matched:
            lines.append(f'- {t.name} -> "{t.phrase}"')
    visual_lines = [
        f'- Agar {t.visual_cues} ko\'rinsa -> "{t.phrase}"'
        for t in triggers
        if t.visual_cues.strip()
    ]
    if visual_lines:
        lines.append("Video kadrlariga yoki rasmlarga qarab mos triggerni tanlang (faqat kadrda aniq ko'rinsa):")
        lines.extend(visual_lines)
    return ("\n\n" + "\n".join(lines)) if lines else ""


async def make_caption(llm: LLMClient, cfg: AppConfig, source_text: str, images: Sequence[bytes] = ()) -> CaptionResult:
    imgs = list(images)[: cfg.llm.max_images]
    cap_system = load_prompt("captioner")
    val_system = load_prompt("validator")
    feedback = ""
    problems: list[str] = []
    for attempt in range(1, cfg.caption.max_attempts + 1):
        hint = ""
        if not source_text or len(source_text.strip()) < 80:
            hint = (
                "\n\nKo'rsatma: Manba matni yo'q yoki juda kam. Avval ilova qilingan video kadrlarini yoki rasmlarni diqqat bilan ko'rib chiqing "
                "(masalan, Madina, Makka, Ka'ba yoki boshqa joy va undagi holat). Aynan kadrda ko'ringan joy va jarayonga moslab "
                "(masalan, Madinada bo'lsa 'Madinadagi ziyoratchilarimiz...'), 1–2 ta lo'nda, mazmunli va samimiy jumla yozing. "
                "'Birodar' so'zi mutlaqo ishlatilmasin, o'rniga umumiy 'ziyoratchilarimiz' (ayollar bo'lsa 'hoji onalarimiz', erkaklar bo'lsa 'hoji otalarimiz') deb yozilsin. "
                "Hadis va rivoyatlar mutlaqo ishlatilmasin."
            )
        else:
            hint = (
                "\n\nKo'rsatma: Avval ilova qilingan video kadrlarini yoki rasmlarni ko'rib chiqing, so'ng kadrda ko'ringan holat va matn mazmuniga moslab "
                "(masalan, Madina haqida bo'lsa 'Madinadagi ziyoratchilarimiz...'), 1–2 ta lo'nda, mazmunli va samimiy jumla yozing. "
                "'Birodar' so'zi mutlaqo ishlatilmasin, o'rniga umumiy 'ziyoratchilarimiz' (ayollar bo'lsa 'hoji onalarimiz', erkaklar bo'lsa 'hoji otalarimiz') deb yozilsin. "
                "Hadis va rivoyatlar mutlaqo ishlatilmasin."
            )
        trigger_hint = format_trigger_instructions(source_text, getattr(cfg, "caption_triggers", ()))
        user = f"MANBA MATNI:\n<<<\n{source_text or '(matn yo`q, faqat media)'}\n>>>{hint}{trigger_hint}"
        if feedback:
            user += f"\n\nTuzatish: oldingi izoh quyidagi sabablarga ko'ra rad etildi: {feedback}. Qoidalarga qat'iy rioya qiling."
        try:
            raw = (await llm.generate_json(system=cap_system, user=user, images=imgs)).get("caption")
        except LLMError as exc:
            return CaptionResult(False, reason="llm_error", attempts=attempt, problems=[str(exc)])
        caption = re.sub(r"\s+", " ", raw).strip() if isinstance(raw, str) else ""

        problems = caption_problems(
            caption,
            source_text,
            banned_keywords=cfg.banned_caption_keywords,
            max_length=cfg.caption.max_length,
            max_sentences=getattr(cfg.caption, "max_sentences", 2),
        )
        if not problems:
            vuser = f"MANBA MATNI:\n<<<\n{source_text or '(matn yo`q)'}\n>>>\n\nIZOH:\n<<<\n{caption}\n>>>"
            try:
                verdict = await llm.generate_json(system=val_system, user=vuser, images=imgs)
            except LLMError as exc:
                return CaptionResult(False, reason="llm_error", attempts=attempt, problems=[str(exc)])
            problems = verdict_problems(verdict)
            if not problems:
                return CaptionResult(True, caption, attempts=attempt)
        feedback = ", ".join(problems)
    return CaptionResult(False, reason=_reason(problems), attempts=cfg.caption.max_attempts, problems=problems)
