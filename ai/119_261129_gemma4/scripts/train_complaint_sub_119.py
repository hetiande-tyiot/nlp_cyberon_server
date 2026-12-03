"""訓練檢舉投訴子類 MacBERT。

資料：/home/cvmax/autodl-tmp/119_stt_456939_260930_cleaned.jsonl
只留主類「檢舉投訴」。輸入是通話逐字稿 stt_text（這份資料沒有把報案人、受理員拆開），
標籤是 sub_category。字數按去掉空白後計算：短於 40 字的交接片段、長於 4000 字的異常長稿刪掉。
模型存到 /home/cvmax/autodl-tmp/models/TW-119-BERT-sub_檢舉投訴。
"""

from __future__ import annotations

import json
import random
from collections import Counter
from pathlib import Path

import numpy as np
import torch
from sklearn.metrics import classification_report, f1_score
from sklearn.model_selection import train_test_split
from torch.utils.data import Dataset
from transformers import (
    AutoModelForSequenceClassification,
    AutoTokenizer,
    EarlyStoppingCallback,
    Trainer,
    TrainingArguments,
)

DATA_PATH = Path("/home/cvmax/autodl-tmp/119_stt_456939_260930_cleaned.jsonl")
BASE_MODEL = Path("/home/cvmax/autodl-tmp/models/chinese-macbert-base")
OUT_DIR = Path("/home/cvmax/autodl-tmp/models/TW-119-BERT-sub_檢舉投訴")

MIN_CHARS = 40
MAX_CHARS = 4000
SEED = 42
MAX_LEN = 128


def compact_len(text: str) -> int:
    return len("".join((text or "").split()))


def load_rows() -> tuple[list[dict], int]:
    rows = []
    with DATA_PATH.open(encoding="utf-8") as handle:
        for line in handle:
            item = json.loads(line)
            if item.get("main_category") != "檢舉投訴":
                continue
            text = (item.get("stt_text") or "").strip()
            label = (item.get("sub_category") or "").strip()
            if not text or not label:
                continue
            rows.append({"text": text, "label": label, "n": compact_len(text)})
    return rows, len(rows)


class TextDataset(Dataset):
    def __init__(self, texts, labels, tokenizer):
        self.enc = tokenizer(
            texts, truncation=True, max_length=MAX_LEN, padding=False,
        )
        self.labels = labels

    def __len__(self):
        return len(self.labels)

    def __getitem__(self, index):
        item = {key: self.enc[key][index] for key in self.enc}
        item["labels"] = self.labels[index]
        return item


def resample(indices: list[int], names: list[str], seed: int) -> list[int]:
    """爆竹煙火最多留 1200 筆，少於 80 筆的類補到 80，避免十類權重把信心攤平。"""
    rng = random.Random(seed)
    by_label: dict[str, list[int]] = {}
    for index in indices:
        by_label.setdefault(names[index], []).append(index)
    picked: list[int] = []
    for label, group in by_label.items():
        if len(group) > 1200:
            picked.extend(rng.sample(group, 1200))
        elif len(group) < 80:
            picked.extend(group)
            picked.extend(rng.choices(group, k=80 - len(group)))
        else:
            picked.extend(group)
    rng.shuffle(picked)
    return picked


def compute_metrics(eval_pred):
    logits, labels = eval_pred
    pred = np.argmax(logits, axis=-1)
    return {
        "macro_f1": f1_score(labels, pred, average="macro", zero_division=0),
        "weighted_f1": f1_score(labels, pred, average="weighted", zero_division=0),
        "accuracy": float((pred == labels).mean()),
    }


def split_indices(labels: list[str]) -> tuple[list[int], list[int], list[int]]:
    """樣本少於 5 筆的類全部放進訓練，其餘 8:1:1 分層。"""
    counts = Counter(labels)
    rare = {label for label, count in counts.items() if count < 5}
    common = [i for i, label in enumerate(labels) if label not in rare]
    rare_idx = [i for i, label in enumerate(labels) if label in rare]
    common_labels = [labels[i] for i in common]
    train_c, temp_c = train_test_split(
        common, test_size=0.2, random_state=SEED, stratify=common_labels,
    )
    temp_labels = [labels[i] for i in temp_c]
    val_c, test_c = train_test_split(
        temp_c, test_size=0.5, random_state=SEED, stratify=temp_labels,
    )
    return train_c + rare_idx, val_c, test_c


def main() -> None:
    random.seed(SEED)
    np.random.seed(SEED)
    torch.manual_seed(SEED)

    raw, before = load_rows()
    kept = [row for row in raw if MIN_CHARS <= row["n"] <= MAX_CHARS]
    dropped_short = sum(1 for row in raw if row["n"] < MIN_CHARS)
    dropped_long = sum(1 for row in raw if row["n"] > MAX_CHARS)
    print(f"檢舉投訴清洗前: {before}")
    print(f"刪掉短於 {MIN_CHARS} 字: {dropped_short}")
    print(f"刪掉長於 {MAX_CHARS} 字: {dropped_long}")
    print(f"檢舉投訴清洗後: {len(kept)}")
    print("清洗後次案類:", Counter(row["label"] for row in kept).most_common())

    labels_sorted = [label for label, _count in Counter(row["label"] for row in kept).most_common()]
    label2id = {label: index for index, label in enumerate(labels_sorted)}
    id2label = {index: label for label, index in label2id.items()}
    texts = [row["text"] for row in kept]
    y = [label2id[row["label"]] for row in kept]
    y_names = [row["label"] for row in kept]

    train_i, val_i, test_i = split_indices(y_names)
    print(f"劃分 train/val/test: {len(train_i)}/{len(val_i)}/{len(test_i)}")

    tokenizer = AutoTokenizer.from_pretrained(BASE_MODEL)
    model = AutoModelForSequenceClassification.from_pretrained(
        BASE_MODEL,
        num_labels=len(label2id),
        id2label={str(i): name for i, name in id2label.items()},
        label2id=label2id,
    )
    train_fit = resample(train_i, y_names, SEED)
    print(f"訓練重抽後: {len(train_fit)}", Counter(y_names[i] for i in train_fit).most_common())

    def take(indices):
        return TextDataset(
            [texts[i] for i in indices],
            [y[i] for i in indices],
            tokenizer,
        )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    args = TrainingArguments(
        output_dir=str(OUT_DIR / "checkpoints"),
        num_train_epochs=5,
        per_device_train_batch_size=64,
        per_device_eval_batch_size=128,
        learning_rate=2e-5,
        weight_decay=0.01,
        warmup_ratio=0.1,
        lr_scheduler_type="cosine",
        eval_strategy="epoch",
        save_strategy="epoch",
        load_best_model_at_end=True,
        metric_for_best_model="macro_f1",
        greater_is_better=True,
        bf16=torch.cuda.is_available(),
        seed=SEED,
        logging_steps=20,
        save_total_limit=2,
        report_to=[],
    )
    trainer = Trainer(
        model=model,
        args=args,
        train_dataset=take(train_fit),
        eval_dataset=take(val_i),
        processing_class=tokenizer,
        compute_metrics=compute_metrics,
        callbacks=[EarlyStoppingCallback(early_stopping_patience=2)],
    )
    trainer.train()
    trainer.save_model(OUT_DIR)
    tokenizer.save_pretrained(OUT_DIR)
    label_map = {
        "label2id": label2id,
        "id2label": {str(i): name for i, name in id2label.items()},
    }
    (OUT_DIR / "label_map.json").write_text(
        json.dumps(label_map, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    pred = trainer.predict(take(test_i))
    pred_id = np.argmax(pred.predictions, axis=-1)
    gold = [y[i] for i in test_i]
    names = [id2label[i] for i in range(len(id2label))]
    report = classification_report(
        gold, pred_id, labels=list(range(len(names))), target_names=names,
        digits=4, zero_division=0,
    )
    print(report)
    metrics = {
        "before": before,
        "after": len(kept),
        "dropped_short": dropped_short,
        "dropped_long": dropped_long,
        "min_chars": MIN_CHARS,
        "max_chars": MAX_CHARS,
        "train": len(train_i),
        "val": len(val_i),
        "test": len(test_i),
        "test_macro_f1": float(f1_score(gold, pred_id, average="macro", zero_division=0)),
        "test_weighted_f1": float(f1_score(gold, pred_id, average="weighted", zero_division=0)),
        "test_accuracy": float((pred_id == np.array(gold)).mean()),
        "report": report,
    }
    (OUT_DIR / "training_metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("saved", OUT_DIR)


if __name__ == "__main__":
    main()
