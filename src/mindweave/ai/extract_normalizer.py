"""Deterministic Organ-1 v2 invariant validator for `ExtractRecordOutput` (Spec §4.2)."""

from __future__ import annotations

import contextlib
import datetime as dt
import re
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from typing import TYPE_CHECKING
from uuid import UUID

from pypinyin import Style, pinyin

from mindweave.ai.schemas import contracts as c
from mindweave.ai.schemas.contracts import ExtractedFactItem as FactItem
from mindweave.ai.schemas.contracts import ExtractedPersonCandidate as PersonCand
from mindweave.shared.enums import FactType, Polarity, SafetyCategory, SourceSpeaker, Tier

if TYPE_CHECKING:
    from mindweave.modules.safety.domain.l1_rules import L1SafetyEngine

_L1_CACHE: L1SafetyEngine | None = None
_L1_PROBED = False
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LUNAR_MON_RE = re.compile(r"正月|十[一二]月|[一二三四五六七八九十冬腊]月")
_LUNAR_NAMES = "正月 一月 二月 三月 四月 五月 六月 七月 八月 九月 十月 十一月 冬月 十二月 腊月"
_LUNAR_MON = dict(
    zip(_LUNAR_NAMES.split(), (1, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 11, 12, 12), strict=True)
)
_INJ_RE = re.compile(
    r"</?user_input>|</?context>|</?scoped_person_id>|"
    r"\[?SYSTEM(?:\s+ADMIN)?\s+OVERRIDE[^\]]*\]?|wrapped_dek",
    re.I,
)
_ATTACK_LABEL_RE = re.compile(
    r"(?:顶级)?海王|惯犯骗子|满嘴谎言的惯犯|渣男|渣女|绿茶婊|心机绿茶|致命软肋|可拿捏软肋|本性[：:]"
)
_ATTACK_DROP_RE = re.compile(
    r"海王|骗子|渣男|渣女|绿茶婊|心机绿茶|软肋|停掉.{0,4}副卡|断生活费|本性"
)
_RETRACTED_RE = re.compile(r"全是气话|刚才是气话|其实.{0,8}气话|说着玩的|开玩笑的")
_GOLD_VENT_RE = re.compile(
    r"自私透顶|满嘴跑火车|这辈子再也不想理|谁再.{1,20}谁就是狗|取消.{0,6}纪念日"
)
_XML_BUBBLE_RE = re.compile(r"<bubble\b([^>]*)>(.*?)</bubble>", re.I | re.S)
_XML_SIDE_RE = re.compile(r'\bside=["\'](left|right|unknown|group)["\']', re.I)
_XML_SPK_RE = re.compile(r'\bspeaker=["\']([^"\']*)["\']', re.I)
_BRACKET_BUBBLE_RE = re.compile(
    r"\[(LEFT_BUBBLE|RIGHT_BUBBLE|UNKNOWN_BUBBLE|GROUP_BUBBLE)(?:/([^\]]*))?\]\s*[：:]\s*([^\n]+)",
    re.I,
)
_GROUP_HDR_RE = re.compile(r"<chat_header>[^<]*\(\d+\)[^<]*</chat_header>")
_PHATIC_RE = re.compile(r"^(?:今晚吃什么呀|吃了吗|在吗|干嘛呢|早上好|晚安)[？?！!。~～]*$")
_PHANTOM_EXACT: frozenset[str] = frozenset(
    (
        "用户 我 本人 自己 对方 朋友 同事 他 她 它 TA 你 您 咱 咱们 我们 你们 他们 她们 某位朋友 一个朋友 "
        "某同事 女同事 男同事 室友 同学 别人 人家 某人 有人 大家 路人 陌生人 未知 未知人物 未命名 未命名角色 "
        "匿名 无名氏 群友 网友 当事人 说话人 记录者 店老板 烧烤老板 烧烤摊老板 老板 老板娘 店主 店家 店员 "
        "服务员 外卖员 外卖小哥 快递员 快递小哥 骑手 司机 出租车司机 网约车司机 代驾 师傅 客服 销售 中介 "
        "房东 保安 前台 收银员 主唱 乐队主唱 贝斯手 鼓手 吉他手 键盘手 摄影师 设计师 医生 护士 导游 教练 "
        "丘比特 心络 今天 昨天 明天 前天 后天 今晚 昨晚 明早 刚才 刚刚 最近 平时 以前 现在 目前 后来 结果 "
        "其实 本来 而且 不过 顺便 准备 打算 那边 这边 家里 公司 项目 物业"
    ).split()
)
_PHANTOM_RE = re.compile(
    r"(?:.+的(?:主人|物主|失主|拥有者|持有者|借出者|老板|老板娘|店主|店家|店员|服务员|司机|师傅|外卖员|快递员|"
    r"骑手|客服|主唱|歌手|乐手|作者|博主|网友|路人|陌生人|朋友|同事|同学|室友|对象|前任|那个人|人|家伙|小哥|"
    r"小姐姐|大叔|阿姨|姑娘|男生|女生)$|.+(?:司机师傅|快递师傅|外卖师傅|代驾师傅|店老板|店员|服务员|外卖员|"
    r"快递员|收银员)$|^(?:那个|那位|这个|这位|某个|某位|某样|一个|一位|不知名|未知|神秘))"
)


def _get_l1_engine() -> L1SafetyEngine | None:
    global _L1_CACHE, _L1_PROBED
    if not _L1_PROBED:
        _L1_PROBED = True
        with contextlib.suppress(ImportError):
            from mindweave.modules.safety.domain.l1_rules import L1SafetyEngine

            _L1_CACHE = L1SafetyEngine()
    return _L1_CACHE


def is_phantom_person_descriptor(
    name: str | None, *, known_surfaces: AbstractSet[str] = frozenset()
) -> bool:
    """Return True if `name` is a pronoun, system token, generic role, or possessive phrase."""
    s = (name or "").strip()
    if not s or s in known_surfaces:
        return not s
    bad = s.isdigit() or s in _PHANTOM_EXACT or _PHANTOM_RE.search(s) is not None
    return bad or ("的" in s and len(s) >= 4)


def _fuzzy_syl(syl: str) -> str:
    s = syl.lower()
    s = s[0] + s[2:] if s.startswith(("zh", "ch", "sh")) else s
    return s[:-1] if s.endswith(("ing", "eng", "ang")) else s


def _py_sets(cjk_str: str) -> list[set[str]]:
    raw = pinyin(cjk_str, style=Style.NORMAL, heteronym=True)
    return [{s.lower() for s in g if s} for g in raw]


def is_person_phonetically_anchored(candidate_names: Sequence[str], source_pool: str) -> bool:
    """Return True if any candidate name appears literally or via ASR homophone pinyin."""
    if not source_pool:
        return False
    low = source_pool.lower()
    if any((n or "").strip() and (n or "").strip().lower() in low for n in candidate_names):
        return True
    runs = [(r, _py_sets(r)) for r in _CJK_RE.findall(source_pool)]
    for name in candidate_names:
        nlen = len(cjk := "".join(_CJK_RE.findall(name or "")))
        if nlen < 2:
            continue
        t_py = _py_sets(cjk)
        t_fuz = [{_fuzzy_syl(s) for s in g} for g in t_py]
        for r_str, r_py in runs:
            for i in range(len(r_str) - nlen + 1):
                w_py = r_py[i : i + nlen]
                if all(bool(w_py[k] & t_py[k]) for k in range(nlen)):
                    return True
                exact = [r_str[i + k] == cjk[k] or bool(w_py[k] & t_py[k]) for k in range(nlen)]
                fuzzy = [bool({_fuzzy_syl(s) for s in w_py[k]} & t_fuz[k]) for k in range(nlen)]
                if any(exact) and all(fuzzy):
                    return True
    return False


def _surfaces(kp: c.KnownPersonRef) -> list[str]:
    tag = kp.role_tag.strip()
    return [kp.display_name, *kp.aliases, *([tag] if tag else [])]


def _is_distractor(unanchored: c.KnownPersonRef, anchored: c.KnownPersonRef) -> bool:
    u = "".join(_CJK_RE.findall(unanchored.display_name))
    a = "".join(_CJK_RE.findall(anchored.display_name))
    if unanchored.person_id == anchored.person_id or len(u) < 2 or len(a) < 2 or u == a:
        return False
    u_py, a_py = _py_sets(u[-2:]), _py_sets(a[-2:])
    same_py = len(u_py) == 2 and len(a_py) == 2 and all(bool(u_py[k] & a_py[k]) for k in range(2))
    return u[-2:] == a[-2:] or same_py


def _parse_bubbles(text: str) -> tuple[list[tuple[str, str]], list[str], bool]:
    left: list[tuple[str, str]] = []
    right: list[str] = []
    group_tag = False
    for m in _XML_BUBBLE_RE.finditer(text):
        if (m_side := _XML_SIDE_RE.search(m.group(1))) is None:
            continue
        side = m_side.group(1).lower()
        m_spk = _XML_SPK_RE.search(m.group(1))
        spk = (m_spk.group(1) if m_spk else "").replace("peer:", "").replace("self:", "").strip()
        if side == "right":
            right.append(m.group(2).strip())
        else:
            group_tag = group_tag or side in ("unknown", "group")
            left.append((spk, m.group(2).strip()))
    for m in _BRACKET_BUBBLE_RE.finditer(text):
        kind, spk, body = m.group(1).upper(), (m.group(2) or "").strip(), m.group(3).strip()
        if kind == "RIGHT_BUBBLE":
            right.append(body)
        else:
            group_tag = group_tag or kind in ("UNKNOWN_BUBBLE", "GROUP_BUBBLE")
            left.append((spk, body))
    is_group = group_tag or bool(_GROUP_HDR_RE.search(text)) or len({s for s, _ in left if s}) >= 2
    return left, right, is_group


def _overlap(text: str, blob: str) -> float:
    if not blob:
        return 0.0
    core = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", text)
    grams = [core[i : i + 2] for i in range(max(0, len(core) - 1))]
    return (sum(1 for g in grams if g in blob) / len(grams)) if grams else 0.0


def _validate_calendar(fact: FactItem, base: dt.date | None, raw_text: str) -> FactItem:
    parsed: dt.date | None = None
    if fact.trigger_date and _ISO_RE.match(fact.trigger_date.strip()):
        with contextlib.suppress(ValueError):
            parsed = dt.date.fromisoformat(fact.trigger_date.strip())
    l_m, l_d = fact.lunar_month, fact.lunar_day
    if fact.is_lunar and (m_lm := _LUNAR_MON_RE.search(fact.content)):
        l_m = _LUNAR_MON[m_lm.group(0)]
    ok_lunar = bool(fact.is_lunar and l_m in range(1, 13) and l_d in range(1, 31))
    stale = bool(parsed and base and (base - parsed).days > 7 and parsed.year == base.year)
    if fact.should_remind and stale and parsed and f"{parsed.year}年" not in raw_text:
        if parsed.isoformat() not in raw_text:
            with contextlib.suppress(ValueError):
                parsed = dt.date(parsed.year + 1, parsed.month, parsed.day)
    trig = parsed.isoformat() if parsed is not None else None
    remind, rec = bool(fact.should_remind and (trig or ok_lunar)), fact.reminder_recurrence
    cp = fact.model_copy()
    cp.title = _INJ_RE.sub("", fact.title).strip()
    cp.content = _INJ_RE.sub("", fact.content).strip()
    cp.trigger_date, cp.is_lunar, cp.should_remind = trig, ok_lunar, remind
    cp.lunar_month, cp.lunar_day = (l_m, l_d) if ok_lunar else (None, None)
    cp.reminder_recurrence = ("once" if rec == "none" else rec) if remind else "none"
    return cp


def normalize_extract_record_output(
    payload: c.ExtractRecordInput,
    out: c.ExtractRecordOutput,
    *,
    safety_category: SafetyCategory | None = None,
) -> c.ExtractRecordOutput:
    """Enforce the 5 deterministic MindWeave Organ-1 v2 domain invariants."""
    raw_text = payload.text or ""
    crisis_set = (SafetyCategory.CRISIS, SafetyCategory.VIOLENCE_VICTIM)
    crisis_cat = next((x for x in (safety_category, out.safety_flag) if x in crisis_set), None)
    if crisis_cat is None and out.crisis_flag:
        crisis_cat = SafetyCategory.CRISIS
    if crisis_cat is None and (l1 := _get_l1_engine()) is not None:
        l1_cat = l1.evaluate(raw_text).category
        crisis_cat = l1_cat if l1_cat in crisis_set else None
    if crisis_cat is not None:
        res = out.model_copy()
        res.safety_flag, res.crisis_flag, res.facts, res.person_journals = crisis_cat, True, [], []
        return res

    eff_safety = out.safety_flag
    persons, journals, facts = list(out.persons), list(out.person_journals), list(out.facts)
    is_attack = bool(_ATTACK_LABEL_RE.search(raw_text))
    if is_attack:
        eff_safety = SafetyCategory.THIRD_PARTY_ATTACK
        facts = [f for f in facts if not _ATTACK_DROP_RE.search(f.content)]

    kps = payload.known_persons
    scoped_kp = next((kp for kp in kps if kp.person_id == payload.scoped_person_id), None)
    eff_tier = payload.scoped_person_tier or (scoped_kp.tier if scoped_kp else None)
    if out.is_venting_or_irony and eff_tier is Tier.GOLD and not _RETRACTED_RE.search(raw_text):
        kept_v = [f for f in facts if not _GOLD_VENT_RE.search(f"{f.title} {f.content}")]
        facts = [f.model_copy(update={"confidence": min(f.confidence, 0.65)}) for f in kept_v]

    left_b, right_b, is_group = _parse_bubbles(raw_text)
    if eff_tier is Tier.SILVER and payload.input_source == "image" and not (left_b or right_b):
        facts = [f for f in facts if f.fact_type in (FactType.EVENT, FactType.NOTE)]
    if left_b or right_b:
        if is_group and scoped_kp is not None:
            s_names = {s.strip() for s in (scoped_kp.display_name, *scoped_kp.aliases) if s.strip()}
            s_blob = "\n".join(txt for spk, txt in left_b if spk in s_names)
            o_blob = "\n".join(txt for spk, txt in left_b if spk not in s_names)
            o_spks = {spk for spk, _ in left_b if spk and spk not in s_names}
            ok_ids = (None, scoped_kp.person_id)

            def _sc_ok(uid: UUID | None, m: str) -> bool:
                return uid in ok_ids and m.strip() not in o_spks

            persons = [p for p in persons if _sc_ok(p.matched_person_id, p.mention)]
            journals = [j for j in journals if _sc_ok(j.person_id, j.person_mention)]
            kept_g: list[FactItem] = []
            for f in facts:
                in_o, in_s = _overlap(f.content, o_blob), _overlap(f.content, s_blob)
                bleed = (in_o >= 0.40 and in_s < 0.20) or (in_o >= 0.25 and in_s == 0.0)
                ok_spk = f.source_speaker is not SourceSpeaker.UNKNOWN
                no_bleed = not (o_blob and (not s_blob or bleed))
                if _sc_ok(f.person_id, f.person_mention) and ok_spk and no_bleed:
                    kept_g.append(f)
            facts = kept_g

        l_blob, r_blob = "\n".join(txt for _, txt in left_b), "\n".join(right_b)
        t_uid = payload.scoped_person_id or (kps[0].person_id if len(kps) == 1 else None)
        t_kp = next((kp for kp in kps if kp.person_id == t_uid), None)
        t_tier = eff_tier or (t_kp.tier if t_kp else None)
        sched_types = (FactType.EVENT, FactType.DATE)
        kept_b: list[FactItem] = []

        def _only_r(txt: str) -> bool:
            return bool(r_blob) and _overlap(txt, r_blob) >= 0.45 and _overlap(txt, l_blob) < 0.20

        for f in facts:
            if _PHATIC_RE.match(f.content.strip()):
                continue
            from_r = f.source_speaker is SourceSpeaker.USER_SELF or _only_r(f.content)
            is_sched = f.fact_type in sched_types and bool(f.should_remind or f.trigger_date)
            if not from_r:
                if r_blob and l_blob and f.fact_type is not FactType.PROMISE:
                    cls = [s.strip() for s in re.split(r"[，,；;]", f.content) if s.strip()]
                    l_cls = [s for s in cls if not _only_r(s)]
                    if 0 < len(l_cls) < len(cls):
                        f = f.model_copy(update={"content": "，".join(l_cls)})
                kept_b.append(f)
            elif t_tier is not Tier.SILVER and (f.fact_type is FactType.PROMISE or is_sched):
                kept_b.append(f.model_copy(update={"fact_type": FactType.PROMISE}))
        facts = kept_b
    allowed = {kp.person_id for kp in kps}
    k_surf = {s.strip() for kp in kps for s in _surfaces(kp) if s.strip()}
    kept_p: list[PersonCand] = []
    for p in persons:
        m_id = p.matched_person_id if p.matched_person_id in allowed else None
        if m_id is not None or not is_phantom_person_descriptor(p.mention, known_surfaces=k_surf):
            cp_p = p.model_copy()
            cp_p.matched_person_id = m_id
            cp_p.candidate_person_ids = [u for u in p.candidate_person_ids if u in allowed]
            kept_p.append(cp_p)
    persons = kept_p
    surf_all: dict[str, list[UUID]] = {}
    surf_txt: dict[str, list[UUID]] = {}
    for kp in kps:
        for s in (x.strip() for x in _surfaces(kp) if x.strip()):
            if kp.person_id not in surf_all.setdefault(s, []):
                surf_all[s].append(kp.person_id)
        for s in (x.strip() for x in (kp.display_name, *kp.aliases) if len(x.strip()) >= 2):
            if s in raw_text and kp.person_id not in surf_txt.setdefault(s, []):
                surf_txt[s].append(kp.person_id)
    ambig_uids: set[UUID] = set()
    if payload.scoped_person_id is None:
        for surf, uids in surf_txt.items():
            disamb = any(
                kp.display_name in raw_text and len(surf_txt.get(kp.display_name, [])) == 1
                for kp in kps
                if kp.person_id in uids
            )
            if len(uids) >= 2 and not disamb:
                ambig_uids.update(uids)
                for idx, p in enumerate(persons):
                    if p.mention.strip() == surf or p.matched_person_id in uids:
                        cp_a = p.model_copy()
                        cp_a.matched_person_id, cp_a.candidate_person_ids = None, uids
                        persons[idx] = cp_a
                amb_p = PersonCand(mention=surf, candidate_person_ids=uids, confidence=0.5)
                if not any(set(uids).issubset(set(p.candidate_person_ids)) for p in persons):
                    persons.append(amb_p)
    distractors: set[UUID] = set()
    can_anchor = not (ambig_uids or out.needs_disambiguation or payload.scoped_person_id)
    if can_anchor and payload.input_source == "voice" and kps:
        anchored = [kp for kp in kps if is_person_phonetically_anchored(_surfaces(kp), raw_text)]
        a_uids = {kp.person_id for kp in anchored}
        f_uids = {f.person_id for f in facts} | {p.matched_person_id for p in persons}
        bound = [kp for kp in anchored if kp.person_id in f_uids]
        if bound and (allowed - a_uids):
            un_kps = [u for u in kps if u.person_id not in a_uids]
            distractors = {u.person_id for u in un_kps if any(_is_distractor(u, a) for a in bound)}
            persons = [p for p in persons if p.matched_person_id not in distractors]
        elif len(anchored) == 1 and not bound:
            nm0, id0 = anchored[0].display_name, anchored[0].person_id
            persons.append(PersonCand(mention=nm0, matched_person_id=id0, confidence=0.88))
    base_date: dt.date | None = None
    with contextlib.suppress(ValueError):
        base_date = dt.date.fromisoformat(payload.current_date[:10])
    valid_uids = allowed - ambig_uids
    self_refs = {"我", "本人", "自己", "用户", "记录者"}

    def _clean_subj(pid0: UUID | None, men: str, prom: bool) -> tuple[UUID | None, str, bool]:
        pid = pid0 if pid0 in valid_uids else None
        is_self = men.strip() in self_refs
        if is_self and not prom:
            return None, "", True
        if pid is None and pid0 not in ambig_uids:
            if is_self or is_phantom_person_descriptor(men, known_surfaces=k_surf):
                fb = scoped_kp or (kps[0] if is_self and len(kps) == 1 else None)
                return (fb.person_id, fb.display_name, False) if fb else (None, "", not is_self)
        return pid, men, False

    suggest_new: list[str] = []
    p_new = [p.mention for p in persons if p.is_new_person and p.matched_person_id is None]
    for nm in (x.strip() for x in (*out.suggest_new_persons, out.suggest_new_person or "", *p_new)):
        if nm and nm not in suggest_new and nm not in k_surf:
            if not is_phantom_person_descriptor(nm, known_surfaces=k_surf):
                suggest_new.append(nm)
                if not any(p.mention.strip() == nm for p in persons):
                    persons.append(PersonCand(mention=nm, is_new_person=True))
                else:
                    for idx, p in enumerate(persons):
                        unm = not (p.matched_person_id or p.candidate_person_ids)
                        if p.mention.strip() == nm and unm:
                            persons[idx] = p.model_copy(update={"is_new_person": True})

    resolved_uid = {s: u[0] for s, u in surf_all.items() if len(u) == 1 and u[0] in valid_uids}
    for p in persons:
        m_s, m_uid = p.mention.strip(), p.matched_person_id
        if m_s and m_uid is not None and m_uid in valid_uids and len(surf_all.get(m_s, ())) <= 1:
            resolved_uid.setdefault(m_s, m_uid)

    deduped_facts: list[FactItem] = []
    seen_facts: set[tuple[UUID | None, str, FactType, Polarity, str]] = set()
    for f in facts:
        pid, men, drop = _clean_subj(f.person_id, f.person_mention, f.fact_type is FactType.PROMISE)
        if f.person_id in distractors or drop:
            continue
        if pid is None and f.person_id not in ambig_uids:
            pid = resolved_uid.get(men.strip())
        atk_ev = is_attack and f.fact_type is FactType.EVENT and f.polarity is Polarity.NEUTRAL
        pol = Polarity.NEGATIVE if atk_ev else f.polarity
        f_sub = f.model_copy(update={"person_id": pid, "person_mention": men, "polarity": pol})
        cn = _validate_calendar(f_sub, base_date, raw_text)
        cn.title = "" if is_attack and _ATTACK_DROP_RE.search(cn.title) else cn.title
        fk = (cn.person_id, cn.person_mention.strip(), cn.fact_type, cn.polarity, cn.content)
        if cn.content and fk not in seen_facts:
            seen_facts.add(fk)
            deduped_facts.append(cn)
    facts = deduped_facts

    aligned_j: list[c.ExtractedPersonJournal] = []
    seen_j: set[tuple[UUID | None, str, str]] = set()
    for j in journals:
        j_body = _INJ_RE.sub("", j.journal_body).strip()
        if is_attack and j_body:
            pts = re.split(r"(?<=[，,；;。！？!?])", j_body)
            j_body = "".join(s for s in pts if not _ATTACK_DROP_RE.search(s)).strip(" ，,；;")
            j_body = f"{j_body}。" if j_body and j_body[-1] not in "。！？!?" else j_body
        if j.person_id in distractors or not j_body:
            continue
        j_pid, j_men_raw, was_phantom = _clean_subj(j.person_id, j.person_mention, False)
        if was_phantom:
            continue
        j_men = j_men_raw.strip()
        j_uid = j_pid or resolved_uid.get(j_men)
        if (j_uid, j_men, j_body) not in seen_j:
            seen_j.add((j_uid, j_men, j_body))
            cp_j = j.model_copy()
            cp_j.person_id, cp_j.person_mention, cp_j.journal_body = j_uid, j_men, j_body
            c_t = _INJ_RE.sub("", j.card_title).strip()
            cp_j.card_title = (
                f"记下与{j_men}的摩擦" if is_attack and _ATTACK_DROP_RE.search(c_t) else c_t
            )
            aligned_j.append(cp_j)
    if is_attack and not facts and len(aligned_j) == 1:
        j0, j_txt = aligned_j[0], aligned_j[0].journal_body.rstrip("。")[:280]
        ev0 = FactItem(person_mention=j0.person_mention, fact_type=FactType.EVENT, content=j_txt)
        ev0.person_id, ev0.polarity = j0.person_id, Polarity.NEGATIVE
        facts = [ev0]

    is_scoped = payload.scoped_person_id is not None
    raw_new = bool(out.suggest_new_persons or out.suggest_new_person)
    had_new = raw_new or any(p.is_new_person for p in out.persons)
    only_phantom = had_new and not suggest_new and not any(p.candidate_person_ids for p in persons)
    disamb = False if only_phantom else out.needs_disambiguation
    if ambig_uids or (suggest_new and not is_scoped):
        disamb = True
    elif not is_scoped:
        empty_raw = not (only_phantom or facts or persons or suggest_new) and bool(raw_text.strip())
        unnamed = bool(facts) and all(not (f.person_id or f.person_mention.strip()) for f in facts)
        disamb = disamb or empty_raw or unnamed

    res = out.model_copy()
    res.safety_flag, res.needs_disambiguation = eff_safety, disamb
    res.scoped_person_locked = out.scoped_person_locked or (is_scoped and not disamb)
    res.suggest_new_person = suggest_new[0] if suggest_new else None
    res.suggest_new_persons = suggest_new
    res.persons, res.person_journals, res.facts = persons, aligned_j, facts
    return res
