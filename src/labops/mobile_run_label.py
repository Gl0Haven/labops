"""Display names for already sanitized, phone-visible experiment labels."""
import re


def run_label(title: str | None, basename: str | None) -> tuple[str, str]:
    if title:
        parts = re.split(r"\s+[—–|·-]\s+|[：:|]\s*", title, maxsplit=1)
        name = parts[0].strip() or title
        summary = parts[1].strip() if len(parts) == 2 else ""
    else:
        name = basename or "实验"
        summary = ""
    # Managed run directories often append the launch date and clock.
    name = re.sub(r"[-_](?:20\d{6})(?:[-_T]\d{6})?(?=$|[-_])", "", name)
    name = re.sub(r"^run[-_]+", "", name, flags=re.I) or "实验"
    if not summary:
        kinds = {"smoke": "冒烟验证", "formal": "正式实验", "probe": "探针实验",
                 "replay": "结果回放", "audit": "结果核查", "train": "模型训练",
                 "eval": "模型评估", "inference": "模型推理", "resume": "断点续跑"}
        words = re.findall(r"[a-z]+", name.lower())
        summary = " · ".join(dict.fromkeys(kinds[word] for word in words if word in kinds))
    if len(name) > 30:
        summary = summary or title or name
        name = name[:20].rstrip("-_ ") + "…" + name[-8:].lstrip("-_ ")
    return name, summary or title or ""
