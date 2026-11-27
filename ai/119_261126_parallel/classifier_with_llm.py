"""
classifier_with_llm.py
━━━━━━━━━━━━━━━━━━━━━━
MacBERT 分層分類 + LLM 複核 純函式庫

適用模型:
  - 分類器: models/TW-119-BERT-sub_救護/
             models/TW-119-BERT-sub_火警/
  - LLM:    models/TW-119-Model/TW-119-Model.gguf

觸發邏輯:
  若分類器的預測標籤屬於「高頻誤判標籤集合」，則將文字送入 LLM 進行語義複核；
  最終以 LLM 的判斷為準。

對外介面:
  SubCategoryClassifier   — 單個子類分類器（含 LLM 複核）
  predict_119             — 便捷函式，一次性對文字完成分類+複核
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from threading import Lock
from typing import Optional

import numpy as np
import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer

# ─────────────────────────────────────────────────────────────────────────────
# 常數：高頻誤判對 & 觸發標籤
# 資料來源: export_misclassified.py 生成的 error_distribution
# ─────────────────────────────────────────────────────────────────────────────

# (真實標籤 → 預測標籤) 高頻誤判對（誤判數量超過門檻值的對）
# 用於文件說明；實際觸發邏輯使用下方派生的 _LLM_TRIGGER_LABELS
_CONFUSION_PAIRS: dict[str, list[tuple[str, str]]] = {
    "救護": [
        ("急病",   "一般受傷"), ("急病",   "路倒"),    ("一般受傷", "急病"),
        ("急病",   "其它"),   ("一般受傷", "路倒"),    ("急病",   "車禍"),
        ("車禍",   "路倒"),   ("一般受傷", "車禍"),    ("急病",   "精神異常"),
        ("路倒",   "一般受傷"), ("車禍",   "一般受傷"), ("車禍",   "急病"),
        ("路倒",   "急病"),   ("路倒",   "車禍"),    ("精神異常", "急病"),
        ("其它",   "急病"),   ("一般受傷", "打架受傷"),
    ],
    "火警": [
        ("集合住宅", "查看案件"), ("查看案件", "集合住宅"),
        ("查看案件", "警報器作響"), ("查看案件", "電線桿(電纜)"),
        ("警報器作響", "查看案件"), ("集合住宅", "警報器作響"),
        ("警報器作響", "集合住宅"), ("集合住宅", "電線桿(電纜)"),
        ("電線桿(電纜)", "查看案件"),
    ],
}

# 對於每個主類別，當分類器的預測標籤在此集合中時，觸發 LLM 複核
_LLM_TRIGGER_LABELS: dict[str, set[str]] = {
    main_cat: {pair[1] for pair in pairs}
    for main_cat, pairs in _CONFUSION_PAIRS.items()
}

# ─────────────────────────────────────────────────────────────────────────────
# LLM Prompt 設定：各子類的標籤描述（繁體中文，與報案語境一致）
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# 分類提示詞：針對高噪音 STT 文字，改用關鍵詞優先順序規則而非語義描述
# 文字特點：語音轉文字、重複詞多、台灣口語腔調、報案人與接線員對話交織
# ─────────────────────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = (
    "你是119報案電話分類專家。"
    "文字為語音辨識轉寫，含噪音與重複詞，請聚焦關鍵詞與核心語義。"
    "只輸出類別名稱，禁止輸出任何其他文字。"
)

# 關鍵詞規則型提示詞（按優先順序排列，越靠前優先順序越高）
_RULE_PROMPTS: dict[str, str] = {

    "火警": """\
【報案原文】
{text}

【分類器預測（供參考）】
{top3_block}

【各類別判斷特徵】
關鍵詞是「線索」而非「充分條件」，需結合整體語義判斷事故的真正主體。

▸ 電線桿(電纜)
  主體是電線桿/電纜/電箱/變壓器本身起火冒煙
  常見詞：電線桿、電纜、電箱、變電箱、走火、電線起火、變壓器
  ✗ 排除：只是提到電線桿是地點（如「電線桿旁的大樓失火」→選集合住宅）

▸ 警報器作響
  火警偵測系統自動觸發，現場未目擊明火，多為疑似誤報
  常見詞：警報器、偵測器、自動警報設備、一直叫/響
  ✗ 排除：警報響起後確認有實際火災（→改選集合住宅）

▸ 集合住宅
  住宅建築（公寓/大樓/透天厝）有實際火災，目擊明火或大量濃煙，情況緊急
  常見詞：失火、著火、起火、冒煙，且提及樓層/大樓/住家
  ✗ 排除：只聞到異味但未目擊明火或大量煙霧

▸ 查看案件
  情況不明，派員到場確認，報案人不確定是否為真實火災
  常見情境：聞到燒焦味/瓦斯味但找不到火源、輕微煙霧原因不明、鄰居反映異味
  ✗ 排除：已有明確起火跡象（有火焰/大量濃煙）

⚠️ 易混淆提示：
  集合住宅 vs 查看案件 → 有無目擊明火或大量濃煙是關鍵，「有煙有火」→集合住宅，「聞到味道不確定」→查看案件
  集合住宅 vs 警報器作響 → 警報響後有找到真實火源 → 集合住宅

請直接回答類別名稱，禁止輸出其他任何內容。""",

    "救護": """\
【報案原文】
{text}

【分類器預測（供參考）】
{top3_block}

【各類別判斷特徵】
關鍵詞是「線索」而非「充分條件」，需結合整體語義判斷事故的真正主體。

▸ 割腕
  傷者以利器自傷手腕，為自殺/自傷行為
  常見詞：割腕、割自己、自傷、用刀割手腕

▸ 吞食藥物
  誤食或故意服用過量藥物/毒物/化學品
  常見詞：吃藥、服毒、誤食藥、吞藥、藥物過量、喝農藥

▸ 車禍
  交通事故造成傷亡，事故主體是車輛碰撞
  常見詞：車禍、被車撞、機車、撞車、追撞、肇事、騎車摔車
  ✗ 排除：只是描述發生地點在路上（如「路上有人昏倒」→看其他特徵）

▸ 打架受傷
  人際暴力衝突導致受傷，有施暴者存在
  常見詞：打架、被打、互毆、持刀、砍傷、攻擊
  ✗ 排除：傷者是自傷（→割腕）

▸ 精神異常
  精神疾病發作或嚴重情緒失控，非一般急病
  常見詞：精神疾病、精神障礙、發作、攻擊傾向、亂叫亂跑、行為怪異
  ✗ 排除：只是情緒激動但有明確身體急症（→急病）

▸ 路倒
  路邊/公共場所發現「不認識的陌生人」倒臥，報案人是路過發現者
  特徵：「有個人倒在...」「不知道是誰」，報案人與傷者互不認識
  ✗ 排除：報案人認識傷者（家人/朋友在路上倒下→急病或一般受傷）

▸ 一般受傷
  有明確外力造成傷口（跌倒/碰撞/撞傷/割傷），傷者身份已知，非車禍或打架
  常見情境：在家跌倒、被東西砸到、意外割傷

▸ 急病
  熟識的人（家人/朋友/自己）突發身體不適：心臟、中風、昏倒、呼吸困難，無外力因素
  常見詞：不舒服、昏倒、喘不過氣、心臟病、中風

▸ 其它
  明確不屬於以上任何類別（如轉接案件、確認家屬過世、工地等特殊情況）
  若有任何類別部分符合，優先選那個類別

⚠️ 易混淆提示：
  路倒 vs 急病 → 是否認識傷者：陌生人→路倒，家人/朋友/自己→急病
  一般受傷 vs 急病 → 有無外力碰撞：跌倒/撞到→一般受傷，自發身體不適→急病
  精神異常 vs 其它 → 有行為失控/精神病史→精神異常，其餘特殊情況→其它

請直接回答類別名稱，禁止輸出其他任何內容。""",
}

# ─────────────────────────────────────────────────────────────────────────────
# 推理結果資料類
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class PredictionResult:
    stt_text:        str
    main_category:   str
    final_label:     str                   # 最終采用的子類標籤
    classifier_label: str                  # 分類器原始預測
    classifier_conf: float                 # 分類器信心值
    all_probs:       dict[str, float]      # 各類別機率
    llm_triggered:   bool = False          # 是否觸發了 LLM
    llm_label:       Optional[str] = None  # LLM 判斷結果（觸發時有值）
    llm_raw_output:  Optional[str] = None  # LLM 原始輸出（除錯用）
    category:        str = field(init=False)

    def __post_init__(self):
        self.category = f"{self.main_category}-{self.final_label}"

    def to_dict(self) -> dict:
        return {
            "stt_text":         self.stt_text,
            "main_category":    self.main_category,
            "final_label":      self.final_label,
            "category":         self.category,
            "classifier_label": self.classifier_label,
            "classifier_conf":  round(self.classifier_conf, 6),
            "all_probs":        {k: round(v, 6) for k, v in self.all_probs.items()},
            "llm_triggered":    self.llm_triggered,
            "llm_label":        self.llm_label,
            "llm_raw_output":   self.llm_raw_output,
        }


# ─────────────────────────────────────────────────────────────────────────────
# LLM 封裝
# ─────────────────────────────────────────────────────────────────────────────

class _LLMReviewer:
    """
    使用 llama-cpp-python 載入 GGUF 模型，對分類結果進行語義複核。
    執行緒安全（內建 Lock）。
    """

    # 固定 prompt 骨架大約佔 200~400 tokens（系統提示 + 標籤描述塊）
    # stt_text 截斷到此字元數，確保總 prompt 不超過 n_ctx
    _MAX_TEXT_CHARS: int = 800

    def __init__(
        self,
        model_path: str,
        n_ctx: int = 4096,
        n_gpu_layers: int = -1,
        temperature: float = 0.1,
        verbose: bool = False,
    ):
        try:
            from llama_cpp import Llama
        except ImportError as e:
            raise RuntimeError(
                "未安裝 llama-cpp-python。\n"
                "請先安裝：\n"
                "  CMAKE_ARGS='-DGGML_CUDA=on' "
                "pip install llama-cpp-python==0.3.23 --force-reinstall --no-cache-dir"
            ) from e

        if not os.path.isfile(model_path):
            raise FileNotFoundError(f"GGUF 模型文件不存在: {model_path}")

        self._llm = Llama(
            model_path=model_path,
            n_ctx=n_ctx,
            n_gpu_layers=n_gpu_layers,
            verbose=verbose,
            flash_attn=True,
        )
        self._temperature = temperature
        self._lock = Lock()

    def _build_prompt(self, messages: list[dict]) -> str:
        """構建 ChatML 格式的 prompt。"""
        chunks = []
        for m in messages:
            role    = m.get("role", "user")
            content = m.get("content", "")
            # 在 user 段注入 /no_think 關閉思維鏈輸出
            if role == "user" and "/no_think" not in content:
                content = "/no_think\n\n" + content
            chunks.append(f"<|im_start|>{role}\n{content}<|im_end|>")
        chunks.append("<|im_start|>assistant\n<think>\n\n</think>\n\n")
        return "\n".join(chunks)

    def classify(
        self,
        text: str,
        main_category: str,
        classifier_pred: str,
        valid_labels: list[str],
        all_probs: Optional[dict[str, float]] = None,
    ) -> tuple[str, str]:
        """
        讓 LLM 判斷正確分類。

        參數
        ----
        all_probs : dict | None
            分類器各類別機率，傳入後 prompt 中會展示 top-3 以輔助 LLM 判斷。

        回傳: (matched_label, raw_output)
          - matched_label: 從 valid_labels 中匹配的標籤（匹配失敗時回傳 classifier_pred）
          - raw_output:    LLM 原始輸出文字
        """
        # 截斷過長文字，防止 prompt 超出 n_ctx
        text_truncated = text[: self._MAX_TEXT_CHARS]
        if len(text) > self._MAX_TEXT_CHARS:
            text_truncated += "…"

        # 分類器 top-3 預測塊
        if all_probs:
            top3 = sorted(all_probs.items(), key=lambda x: -x[1])[:3]
            top3_block = "  " + "／".join(
                f"{lbl}（{prob:.0%}）" for lbl, prob in top3
            )
        else:
            top3_block = f"  {classifier_pred}"

        # 使用關鍵詞規則型提示詞（若無對應模板則退回簡單格式）
        template = _RULE_PROMPTS.get(main_category)
        if template:
            user_content = template.format(
                text=text_truncated,
                top3_block=top3_block,
            )
        else:
            # 備援：簡單列舉標籤
            label_list = "、".join(valid_labels)
            user_content = (
                f"【報案原文】\n{text_truncated}\n\n"
                f"【分類器預測】\n{top3_block}\n\n"
                f"【可選類別】{label_list}\n\n"
                "請直接回答類別名稱，禁止輸出其他任何內容。"
            )
        messages = [
            {"role": "system",  "content": _SYSTEM_PROMPT},
            {"role": "user",    "content": user_content},
        ]
        prompt = self._build_prompt(messages)

        try:
            with self._lock:
                result = self._llm.create_completion(
                    prompt=prompt,
                    max_tokens=16,
                    stop=["<|im_end|>", "<|endoftext|>", "\n", "，", "。"],
                    temperature=self._temperature,
                    top_p=0.8,
                    top_k=20,
                    repeat_penalty=1.0,
                )
            raw = (result.get("choices") or [{}])[0].get("text", "").strip()
        except ValueError as e:
            # prompt 仍超出 n_ctx（極少發生），退回到分類器結果
            raw = f"[CONTEXT_OVERFLOW: {e}]"

        matched = _match_label(raw, valid_labels, fallback=classifier_pred)
        return matched, raw


def _match_label(raw: str, valid_labels: list[str], fallback: str) -> str:
    """
    從 LLM 原始輸出中匹配最接近的合法標籤。
    1. 完全匹配
    2. 子串匹配（raw 包含 label 或 label 包含 raw）
    3. 退回到 fallback
    """
    raw_clean = raw.strip().strip("「」『』【】\"'")

    # 完全匹配
    if raw_clean in valid_labels:
        return raw_clean

    # 子串匹配（精確包含）
    for lbl in valid_labels:
        if lbl in raw_clean or raw_clean in lbl:
            return lbl

    # 去除括號等特殊字元後再次嘗試
    raw_simple = re.sub(r"[()（）\s]", "", raw_clean)
    for lbl in valid_labels:
        lbl_simple = re.sub(r"[()（）\s]", "", lbl)
        if lbl_simple in raw_simple or raw_simple in lbl_simple:
            return lbl

    return fallback


# ─────────────────────────────────────────────────────────────────────────────
# 分類器封裝
# ─────────────────────────────────────────────────────────────────────────────

class SubCategoryClassifier:
    """
    MacBERT 子類分類器 + LLM 複核。

    參數
    ----
    main_category : str
        主類別名稱，如 "救護" 或 "火警"
    model_dir : str
        MacBERT 子類模型目錄（含 label_map.json）
    llm_model_path : str | None
        GGUF 模型路徑。為 None 時禁用 LLM 複核。
    confidence_threshold : float
        分類器信心值低於此值時才考慮觸發 LLM（預設 0.90）。
        設為 1.0 則對所有高頻誤判類別都觸發，無論信心值高低。
    max_len : int
        MacBERT 最大輸入長度（與訓練時一致）
    device : str | None
        "cuda" / "cpu"，預設自動檢測
    llm_n_gpu_layers : int
        放到 GPU 的 LLM 層數，-1 表示全部放到 GPU
    llm_verbose : bool
        是否印出 LLM 除錯資訊

    注意
    ----
    LLM 內部 n_ctx 預設 4096。輸入文字超過 800 字元時會自動截斷以防止
    prompt 超出上下文視窗；極端情況下仍溢位時會退回到分類器結果。
    """

    def __init__(
        self,
        main_category: str,
        model_dir: str,
        llm_model_path: Optional[str] = None,
        confidence_threshold: float = 1.0,
        max_len: int = 128,
        device: Optional[str] = None,
        llm_n_gpu_layers: int = -1,
        llm_verbose: bool = False,
    ):
        self.main_category        = main_category
        self.confidence_threshold = confidence_threshold
        self.max_len              = max_len
        self.device               = device or ("cuda" if torch.cuda.is_available() else "cpu")

        # 載入 MacBERT 分類器
        label_map_path = os.path.join(model_dir, "label_map.json")
        if not os.path.isfile(label_map_path):
            raise FileNotFoundError(f"label_map.json 不存在: {label_map_path}")
        with open(label_map_path, encoding="utf-8") as f:
            lm = json.load(f)
        self._label2id = lm["label2id"]
        self._id2label = {int(k): v for k, v in lm["id2label"].items()}
        self._valid_labels = [self._id2label[i] for i in range(len(self._id2label))]

        self._tokenizer = AutoTokenizer.from_pretrained(model_dir)
        self._model     = AutoModelForSequenceClassification.from_pretrained(model_dir)
        self._model.eval().to(self.device)

        # LLM 觸發集合（當前主類別的高頻誤判預測標籤）
        self._trigger_labels = _LLM_TRIGGER_LABELS.get(main_category, set())

        # 載入 LLM（可選）
        self._llm: Optional[_LLMReviewer] = None
        if llm_model_path:
            self._llm = _LLMReviewer(
                model_path=llm_model_path,
                n_gpu_layers=llm_n_gpu_layers,
                verbose=llm_verbose,
            )

    # ── 內部推理 ──────────────────────────────────────────────────────────────

    def _classifier_infer(
        self, texts: list[str]
    ) -> list[tuple[str, float, dict[str, float]]]:
        """
        批次推理，回傳 [(pred_label, confidence, all_probs), ...]。
        """
        inputs = self._tokenizer(
            texts,
            return_tensors="pt",
            truncation=True,
            max_length=self.max_len,
            padding=True,
        )
        inputs = {k: v.to(self.device) for k, v in inputs.items()}
        with torch.no_grad():
            logits = self._model(**inputs).logits
        probs_np = torch.softmax(logits, dim=-1).cpu().numpy()

        results = []
        for prob_row in probs_np:
            pred_id = int(np.argmax(prob_row))
            pred_label = self._id2label[pred_id]
            confidence = float(prob_row[pred_id])
            all_probs = {self._id2label[i]: float(prob_row[i]) for i in range(len(prob_row))}
            results.append((pred_label, confidence, all_probs))
        return results

    # ── 公開介面 ──────────────────────────────────────────────────────────────

    def predict(self, text: str) -> PredictionResult:
        """對單條文字進行分類（含 LLM 複核）。"""
        results = self.predict_batch([text])
        return results[0]

    def predict_batch(self, texts: list[str]) -> list[PredictionResult]:
        """
        批次分類（含 LLM 複核）。
        分類器階段全量批次；LLM 階段僅對觸發條件成立的樣本逐條呼叫。
        """
        if not texts:
            return []

        # Step 1: 分類器批次推理
        cls_results = self._classifier_infer(texts)

        # Step 2: 對每條結果判斷是否觸發 LLM
        # 觸發條件：pred_label 屬於高頻誤判集合，且信心值低於門檻值
        # 若 confidence_threshold=1.0，則只要在觸發集合中就必觸發（不看信心值）
        output = []
        for text, (pred_label, conf, all_probs) in zip(texts, cls_results):
            llm_triggered = False
            llm_label     = None
            llm_raw       = None

            if (
                self._llm is not None
                and pred_label in self._trigger_labels
                and conf < self.confidence_threshold
            ):
                llm_triggered = True
                llm_label, llm_raw = self._llm.classify(
                    text=text,
                    main_category=self.main_category,
                    classifier_pred=pred_label,
                    valid_labels=self._valid_labels,
                    all_probs=all_probs,
                )

            final_label = llm_label if (llm_triggered and llm_label) else pred_label

            output.append(PredictionResult(
                stt_text=text,
                main_category=self.main_category,
                final_label=final_label,
                classifier_label=pred_label,
                classifier_conf=conf,
                all_probs=all_probs,
                llm_triggered=llm_triggered,
                llm_label=llm_label,
                llm_raw_output=llm_raw,
            ))

        return output

    @property
    def valid_labels(self) -> list[str]:
        """回傳該分類器支援的所有標籤列表。"""
        return list(self._valid_labels)

    @property
    def trigger_labels(self) -> set[str]:
        """回傳會觸發 LLM 複核的預測標籤集合。"""
        return set(self._trigger_labels)


# ─────────────────────────────────────────────────────────────────────────────
# 便捷函式：同時管理救護和火警兩個分類器
# ─────────────────────────────────────────────────────────────────────────────

class _ClassifierRegistry:
    """懶載入並快取多個 SubCategoryClassifier 實例。"""

    def __init__(self):
        self._registry: dict[str, SubCategoryClassifier] = {}

    def register(self, classifier: SubCategoryClassifier):
        self._registry[classifier.main_category] = classifier

    def get(self, main_category: str) -> Optional[SubCategoryClassifier]:
        return self._registry.get(main_category)

    def predict(self, text: str, main_category: str) -> Optional[PredictionResult]:
        clf = self.get(main_category)
        if clf is None:
            return None
        return clf.predict(text)


def build_classifiers(
    models_base: str = "models/",
    llm_model_path: Optional[str] = None,
    confidence_threshold: float = 1.0,
    device: Optional[str] = None,
    llm_n_gpu_layers: int = -1,
    llm_verbose: bool = False,
    enable_llm: bool = False,
) -> _ClassifierRegistry:
    """
    一次性構建救護和火警兩個分類器並註冊到 registry。

    參數
    ----
    models_base : str
        模型根目錄（含 TW-119-BERT-sub_救護/ 和 TW-119-BERT-sub_火警/）
    llm_model_path : str | None
        GGUF 模型路徑；設為 None 或 enable_llm=False 時禁用 LLM
    confidence_threshold : float
        信心值門檻值，低於此值時觸發 LLM 複核
    enable_llm : bool
        是否啟用 LLM 複核（方便快速切換純分類器模式）
    """
    _MODEL_DIRS = {
        "救護": "TW-119-BERT-sub_救護",
        "火警": "TW-119-BERT-sub_火警",
        # 8 類：其他、山難、瓦斯漏氣(建築物)、跳樓、跳水、車禍救助、開瓦斯自殺、電梯受困。
        "緊急救援": "TW-119-BERT-sub_緊急救援",
        # 目錄不存在就跳過；災害流程不靠子類才能問。
        "災害": "TW-119-BERT-sub_災害",
    }
    _llm_path = llm_model_path if enable_llm else None

    registry = _ClassifierRegistry()
    for main_cat, dirname in _MODEL_DIRS.items():
        model_dir = os.path.join(models_base, dirname)
        try:
            clf = SubCategoryClassifier(
                main_category=main_cat,
                model_dir=model_dir,
                llm_model_path=_llm_path,
                confidence_threshold=confidence_threshold,
                device=device,
                llm_n_gpu_layers=llm_n_gpu_layers,
                llm_verbose=llm_verbose,
            )
            registry.register(clf)
            print(f"[build_classifiers] 已載入: {main_cat}  "
                  f"({len(clf.valid_labels)} 類, "
                  f"LLM觸發標籤: {sorted(clf.trigger_labels)})")
        except Exception as e:
            print(f"[build_classifiers] 跳過 {main_cat}: {e}")

    return registry


def predict_119(
    text: str,
    main_category: str,
    registry: _ClassifierRegistry,
) -> Optional[PredictionResult]:
    """
    便捷函式：對單條文字做子類預測。

    參數
    ----
    text : str
        報案語音轉文字
    main_category : str
        已知的主類別（如 "救護" 或 "火警"）
    registry : _ClassifierRegistry
        由 build_classifiers() 建立的分類器註冊表

    回傳
    ----
    PredictionResult 或 None（若主類別無對應分類器）
    """
    return registry.predict(text, main_category)
