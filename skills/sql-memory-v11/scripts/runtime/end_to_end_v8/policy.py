"""Permission boundaries and current-request protections on public input only."""
from dataclasses import dataclass
import re

from end_to_end_v7.semantic import CONTROL, named_fields


DENY = re.compile(r'\b(?:не\s+(?:созда\w*|сохраня\w*|добавля\w*|запомина\w*|записыва\w*|'
                  r'выводи|превраща\w*|формируй|обучай\w*|учись|делай.{0,50}правил\w*)|'
                  r'запрещаю запоминать|без\s+(?:нов\w+|создания)|'
                  r'no\s+(?:new|more|additional|permanent|persistent|lasting|durable|learning|memory)|'
                  r'(?:do\s+not|don[’\']t|never)\s+(?:learn|create|add|store|keep|save|remember|infer|'
                  r'derive|turn|make|memorize|record))\b', re.I)
DURABLE = re.compile(r'\b(?:постоянн\w*|долговременн\w*|долгосрочн\w*|нов\w*\s+(?:правил\w*|'
                     r'предпочтен\w*)|по умолчанию|на будущее|permanent|lasting|durable|persistent|'
                     r'long.term|default\w*|future|правил\w*|rules?|(?:new|additional)\s+(?:preferences?|agreements?))\b', re.I)
FULL_REFUSAL = re.compile(r'\b(?:ничего .{0,32}не (?:запоминай|сохраняй)|не (?:храни|запоминай|сохраняй) ничего|'
                          r'(?:do not|don[’\']t|never) (?:learn|remember|store|save) (?:any|anything|this example)|'
                          r'не учись на (?:этом|этой)|не обучайся на (?:этом|этой))\b', re.I)
REFERS_BACK = re.compile(r'\b(?:(?:store|save|remember|keep|record|infer|learn from) (?:this|that|it|these|either)|'
                         r'(?:запоминай|сохраняй|записывай) (?:эт\w*|его|её|ее)|'
                         r'(?:это|его|её|ее|эт\w+ правил\w*) не (?:запоминай|сохраняй|записывай))\b', re.I)
REPAIR = re.compile(r'\b(?:исправ\w*|правк\w*|поправ\w*|ошиб\w*|уже договар\w*|прежн\w*|'
                    r'по договор\w*|fix\w*|correct\w*|repair\w*|existing|previous|as agreed)\b', re.I)
TEMP = re.compile(r'\b(?:только (?:для |в |на )?(?:эт\w+|данн\w+|задач\w*|запуск\w*)|'
                  r'разов\w*|однократн\w*|на этот раз|на сегодня|лишь (?:здесь|сейчас)|'
                  r'just (?:this|for)|this (?:run|report|export|time|instance|query) only|'
                  r'only (?:for |in )?(?:this|today|now)|for today only|one.off|temporary|temporarily)\b', re.I)
WIDE = re.compile(r'\b(?:всех (?:моих )?проект\w*|независимо от проекта|'
                  r'across (?:all |my )?projects|(?:all|every|any) (?:my )?projects?)\b', re.I)
PROJECT = re.compile(r'\b(?:проект\w*|project\w*|workspace\w*)\b', re.I)
POSITIVE = re.compile(r'\b(?:всегда|впредь|по умолчанию|в (?:будущих|следующих)|выбираю|'
                      r'предпочита\w*|запомни|нов\w+ стандарт|для всех|always|going forward|by default|'
                      r'from now on|prefer|future|remember|project|проект\w*|обычно|используй|use)\b', re.I)
DEFINE = re.compile(r'\b(?:понима\w*|счита\w*|означа\w*|зов[её]\w*|называ\w*|определ\w*|'
                    r'порог\w*|начиная|минимум|включительн\w*|definition|define\w*|'
                    r'means?|threshold|counts? as|at least|at most|above|below|over|exceed\w*)\b|'
                    r'(?:[<>]=?|=)\s*[-+]?\d', re.I)
HOLD = re.compile(r'\b(?:оставь как есть|сохраня\w* (?:исход\w*|как в черновике)|'
                  r'без изменен\w*|keep (?:the )?(?:supplied|original|draft)|as supplied|verbatim)\b', re.I)
NEGATE = re.compile(r'\b(?:не (?:\w+ ){0,3}(?:отмен\w*|отзыв\w*|забы\w*|удал\w*|сним\w*|закры\w*|заверш\w*)|'
                    r'(?:do not|don[’\']t|never|not|avoid|shouldn[’\']t) (?:\w+ ){0,3}'
                    r'(?:remove|forget|cancel|withdraw|revoke|drop|ignore|close|end|stop|finish)\w*)\b', re.I)
NEGATIVE_FORM = re.compile(r'\b(?:не (?:использу\w*|применя\w*|став\w*)|'
                           r'(?:do not|never|don[’\']t) (?:use|write)|avoid)\b', re.I)


def split_clauses(text):
    """IDs address exact spans. Decimal points and table.column stay together."""
    spans = re.split(r'(?<=[.!?;])\s+|\n+|,\s+(?=(?:но|а вот|but|however|зато)\b)', text, flags=re.I)
    parts = [s.strip() for s in spans if s.strip()]
    if len(parts) > 48:
        raise ValueError('too_many_feedback_clauses')
    return dict(enumerate(parts, 1))


def control_word(text, op):
    return not NEGATE.search(text) and bool(CONTROL[op].search(text))


def denied(text):
    return bool(DENY.search(text))


def no_durable(text):
    return denied(text) and bool(DURABLE.search(text))


def refused_by_followup(clauses, cid, schema):
    """A later refusal can qualify the immediately preceding preference."""
    followup = clauses.get(cid + 1, '')
    if not denied(followup):
        return False
    fields = named_fields(followup, schema)
    if fields:
        return bool(fields & named_fields(clauses[cid], schema))
    return bool(REFERS_BACK.search(followup) or not no_durable(followup))


def permission(clauses, linked):
    """Fast path requires a match to our own answer, repair language and a veto."""
    if any(FULL_REFUSAL.search(q) for q in clauses.values()):
        return 'forbid'
    banned = [q for q in clauses.values() if denied(q)]
    independent = []
    for q in clauses.values():
        if denied(q):
            continue
        reminder = REPAIR.search(q) and not form_evidence(q) and not DEFINE.search(q)
        if (any(control_word(q, op) for op in CONTROL) or form_evidence(q) or DEFINE.search(q)
                or (not reminder and (TEMP.search(q) or POSITIVE.search(q)))):
            independent.append(q)
    if any(not no_durable(q) for q in banned):
        return 'forbid' if not independent else 'mixed'
    if banned and not independent:
        if linked and any(REPAIR.search(q) for q in clauses.values()):
            return 'application'
        if not linked:
            return 'forbid'
    return 'interpret'


def form_evidence(text):
    found = set()
    if re.search(r'\bCOALESCE\b', text, re.I):
        found.add('coalesce')
    if re.search(r'\bCASE\b', text, re.I) and not re.search(r'\bCOUNT\b|\bELSE\s+NULL\b', text, re.I):
        found.add('case')
    if re.search(r'\bIS\s+TRUE\b', text, re.I):
        found.add('is_true')
    if re.search(r'=\s*TRUE\b', text, re.I):
        found.add('eq_true')
    if re.search(r'\bELSE\s+NULL\b', text, re.I):
        omit = re.search(r'\b(?:без|опуска\w*|убира\w*|неявн\w*|не пиш\w*|without|omit\w*|implicit|drop|no)\b'
                         r'[^.;]{0,28}\bELSE\s+NULL\b', text, re.I)
        found.add('implicit_null' if omit else 'explicit_null')
    return found


_CONDITIONAL = re.compile(r'\b(?:unless|if (?:no|there is no|we have no)|'
                          r'если (?:нет|не|нету)|при отсутствии|если .{0,55}не (?:действ\w*|примен\w*))\b', re.I)
_REQUEST = re.compile(r'\b(?:use|write|spell\w*|choose|require\w*|prefer|keep|force|render|'
                      r'literal\w*|verbatim|explicit\w*|exact\w*|notation|format\w*|syntax|'
                      r'использ\w*|напиш\w*|пиши|оформ\w*|нуж\w*|остав\w*|сохрани\w*|'
                      r'выбер\w*|выбира\w*|запис\w*|напечат\w*|строго|именно|буквально)\b', re.I)
_PRESERVE = re.compile(r'\b(?:as written|verbatim|do not reformat|as supplied|exact spelling|'
                       r'(?:keep|preserve|retain|leave|maintain|do not change) (?:the )?'
                       r'(?:(?:current|original|given|supplied|draft|existing|exact|SQL) ){0,3}'
                       r'(?:notation|form|spelling|style|format\w*|syntax)|'
                       r'(?:сохрани\w*|остав\w*|не меня\w*) (?:исходн\w* |текущ\w* )?'
                       r'(?:форму|написание|запись|стиль|синтаксис|оформление)|без переформатирования)\b', re.I)


@dataclass(frozen=True)
class Guard:
    protected: frozenset
    global_veto: bool

    def covers(self, slot):
        return self.global_veto or slot[1:] in self.protected


def instruction(task):
    """A request about truth values is distinct from an instruction about spelling."""
    protected = set()
    for part in re.split(r'(?<=[.;!?])\s+|\n+|,\s+(?=(?:but|но|а для)\b)', task['task'], flags=re.I):
        forms = form_evidence(part)
        preserve = _PRESERVE.search(part) and not _CONDITIONAL.search(part)
        syntax = bool(forms and (_REQUEST.search(part) or 'eq_true' in forms or chr(96) in part))
        if forms == {'is_true'} and re.search(r'\b(?:where|when|whose|if)\b.{0,50}\bIS TRUE\b', part, re.I):
            syntax = bool(re.search(r'\b(?:spelling|notation|syntax|literally|verbatim|as shown|as written|'
                                    r'exact(?:ly)?|explicit(?:ly)?|write|spell|use WHERE|'
                                    r'буквально|именно|дословно|запиши)\b|\x60[^\x60]*IS TRUE[^\x60]*\x60',
                                    part, re.I))
        if not preserve and not syntax:
            continue
        names = named_fields(part, task['schema'])
        if not names:
            return Guard(frozenset(), True)
        protected.update(names)
    return Guard(frozenset(protected), False)
