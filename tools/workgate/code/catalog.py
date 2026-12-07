"""CORE-WORK-01: trusted source catalogue, not candidate-supplied denominators."""
import csv
import hashlib
import json
import re
from pathlib import Path

PINS = {
    "MC002.csv": "6159938fdde8b83bd494ffe992b2cccfc41cee52d97621c41ba4e835afe0d4bf",
    "MP001.json": "07255b4cf304df2382249cbea680a9eccc71d01e4e3d49f124294be441283a4e",
    "TRANSFER.md": "fc5c5f01a3368a60b4db2036c9993c5eee19b2359b2f716b7e528046d60433bd",
    "CORE-DUAL-01.md": "48c627cc7995f2e2a16a1e6d586c3eb00eda9120f40103bf0bc64a0243ed781a",
    "CORE-WORK-01.md": "2d8d85a14b9f5e75e1039d73f0b570c8583d376d1ce86d2c7c6243540a324fdb",
    "accounting.tsv": "e7cad1908df0f5926e071318f3f8ac42e0efe0fddb21310d3605f70047bfdf26",
    "parity.tsv": "23264d23d22eca87db0e7fc0fef75da6752c44fb066a2a2fc06b8d76bb2f0db3",
}
CORE = [
    ("CW-01", "Исходное поручение и все актуальные ТЗ сверены; полный реестр требований и зависимостей.", "review"),
    ("CW-02", "Независимая проверка полноты, карты влияния и неизменности критериев; нет сокращения задания.", "review"),
    ("CW-03", "Ревью первопричины, общего механизма, альтернатив и границ; нет частных обходов.", "review"),
    ("CW-04", "Положительные и граничные проверки реальных обработчиков.", "controlled"),
    ("CW-05", "Намеренно неправильные действия и входы, отказы, переходы состояний и побочные эффекты.", "negative"),
    ("CW-06", "Сквозное выполнение через применимые пользовательские входы; проверка результата и отсутствия лишних действий.", "e2e"),
    ("CW-07", "Тесты обнаруживают намеренно нарушенный инвариант; отдельный отрицательный образец.", "mutation"),
    ("CW-08", "Фактические данные, права, финансы, сохранность и отсутствие дубликатов независимо сверены.", "controlled"),
    ("CW-09", "Актуальная регрессия на конечном кандидате, без пропущенных тестов.", "regression"),
    ("CW-10", "Метрики времени, ресурсов и расходов; измерение применимых нагрузочных сценариев.", "performance"),
    ("CW-11", "Ревью итоговых доказательств, ограничений, живых и имитированных испытаний.", "review"),
    ("CW-12", "Проверяемая поставка: SHA, хеши, команды, резерв/откат и отдельный допуск, где применимо.", "review"),
]
METHODS = {"review","controlled","negative","e2e","mutation","regression","performance","live_model","live_provider"}
PROFILES = {"documents","audit","cards","markets","accounting","platform","full"}
# Broad shared changes deliberately demand the full catalogue. A source name
# mapping is an impact floor, not a claim that semantic impact is computable.
DOMAIN_PATTERNS = {
    "cards": r"(?:^|/)(?:purchase_[^/]*|parser_market(?:/|[^/]*$)|podmasterye-(?:purchase-links|monitoring|bulk-product)[^/]*|podmasterye_bulk_product[^/]*)(?:/|$)",
    "markets": r"(?:^|/)(?:marketplace_matrix(?:/|$)|market_(?:collect|quantity|sync|mapping|catalog)[^/]*|podmasterye_market[^/]*|podmasterye-market[^/]*)(?:/|$)",
    "accounting": r"(?:^|/)(?:podmasterye_(?:book|accounting|recipe)[^/]*|podmasterye-accounting[^/]*)(?:/|$)",
}
def sha(data):
    return hashlib.sha256(data).hexdigest()
def read_sources(root):
    out={}
    for name, expected in PINS.items():
        p=root/name
        if not p.is_file() or p.is_symlink():
            raise ValueError("Missing trusted source: "+name)
        b=p.read_bytes()
        if sha(b)!=expected:
            raise ValueError("Trusted source changed: "+name)
        out[name]=b
    return out
def row(ident, expected, source, method, parent=None):
    return {"id":ident,"expected":expected,"source":source,"methods":[method], "parent":parent}
def mc_method(ident, parent, text):
    if ident=="METHOD-10": return "live_model"
    if ident=="METHOD-11": return "live_provider"
    if ident=="METHOD-04": return "mutation"
    if ident=="METHOD-09" or parent in {"MC-44","MC-45","MC-46"}:return "performance"
    if ident.startswith("NEG-") or ident in {"METHOD-01","METHOD-03","METHOD-05","METHOD-06","METHOD-07","METHOD-08"}:return "negative"
    if ident.startswith("E2E-") or ident=="METHOD-02":return "e2e"
    if parent=="MC-47":return "live_provider"
    if parent in {"MC-08","MC-09","MC-10"} and (".1" in ident or ".2" in ident or ".3" in ident):return "live_provider"
    if parent=="MC-32" and ident.endswith(".1"):return "live_provider"
    if parent=="MC-48":return "live_provider"
    if parent=="MC-49":return "regression"
    if parent=="MC-50" or ident=="METHOD-12":return "review"
    return "controlled"
def catalogue(root, profiles):
    if not profiles or set(profiles)-PROFILES or len(set(profiles))!=len(profiles):
        raise ValueError("Invalid profiles")
    product=bool(set(profiles)-{"documents","audit"})
    if product and set(profiles)&{"documents","audit"}:
        raise ValueError("Do not combine document-only and product acceptance")
    src=read_sources(root)
    result={}
    def add(r):
        if r["id"] in result: raise ValueError("Duplicate source requirement "+r["id"])
        result[r["id"]]=r
    for ident,expected,method in CORE:
        # Document/audit work has no application runtime; still must test the
        # delivered artefacts, negative cases, reproducibility and completeness.
        if not product:
            method="review" if method=="review" else "controlled"
        add(row(ident,expected,"CORE-WORK-01.md",method))
    selected=set(profiles)
    if selected & {"full","platform"}:
        selected.update({"cards","markets","accounting","platform"})
    if "accounting" in selected: selected.add("cards")
    if product:
        for line in src["CORE-DUAL-01.md"].decode().splitlines():
            m=re.match(r"^\| (DUAL-\d\d) \| (.*?) \|$",line)
            if m:add(row(m[1],m[2],"CORE-DUAL-01.md","e2e"))
        if len([k for k in result if k.startswith("DUAL-")])!=8:raise ValueError("DUAL count")
        transfer=[]
        for line in src["TRANSFER.md"].decode().splitlines():
            m=re.match(r"^\| (T\d\d) \| (.*?) \| (.*?) \|$",line)
            if m:transfer.append(m.groups())
        if len(transfer)!=47:raise ValueError("Transfer count")
        common={"T01","T02","T03","T04","T05","T09","T10","T11","T12","T13","T14","T34","T35"}
        if "cards" in selected:common.update({"T21","T22","T23","T24","T25","T26","T43","T44","T45","T46","T47"})
        if "markets" in selected:common.update({"T21","T22","T23","T24","T25","T26"})
        for ident,what,expected in transfer:
            if "platform" in selected or ident in common:
                method="live_provider" if ident in {"T19","T28","T47"} else "regression" if ident=="T34" else "controlled"
                add(row("PF-"+ident,what+": "+expected,"TRANSFER.md",method))
    if "cards" in selected:
        rows=list(csv.DictReader(src["MC002.csv"].decode("utf-8-sig").splitlines(),delimiter=";"))
        if len(rows)!=375:raise ValueError("MC002 count")
        for r in rows:
            ident=r["ID"];parent=ident.split(".")[0] if "." in ident else None
            add(row(ident, r["Критерий / сценарий"]+"\n"+r["Вход и действие"]+"\n"+r["Ожидаемый результат / PASS"]+"\nEvidence: "+r["Обязательные доказательства"],
                    "MC002.csv",mc_method(ident,parent,r["Вход и действие"]),parent))
    if "markets" in selected:
        j=json.loads(src["MP001.json"])
        if len(j["acceptance"])!=40 or len(j["service_templates"])!=19:raise ValueError("MP001 count")
        for r in j["acceptance"]:
            if not r["required"]:raise ValueError("Unexpected non-required MP criterion")
            add(row(r["id"],r["criterion"],"MP001.json","controlled"))
        # Template evidence listed in the owner's source is not discarded.
        for template in j["service_templates"]:
            for ev in j["required_template_evidence"]:
                add(row("MP-"+template+"."+ev,template+": "+ev+"; документированная неприменимость допускается только по исходному контракту и отдельному ревью.","MP001.json","live_provider" if ev=="live_verification" else "controlled"))
    if "accounting" in selected:
        rows=list(csv.DictReader(src["accounting.tsv"].decode().splitlines(),delimiter="\t"))
        if len(rows)!=100:raise ValueError("Accounting count")
        for r in rows:add(row("ACCOUNT-"+r["id"]," | ".join(r.values()),"accounting.tsv","controlled"))
    if "platform" in selected:
        rows=list(csv.DictReader(src["parity.tsv"].decode().splitlines(),delimiter="\t"))
        if len(rows)!=124:raise ValueError("Parity count")
        for r in rows:add(row("PARITY-"+r["id"]," | ".join(r.values()),"parity.tsv","controlled"))
    return result
def impact_floor(paths):
    required=set()
    for p in paths:
        if p=="AGENTS.md" or p.startswith(("docs/","research/")) or p=="README.md" or p.endswith((".md",".rst")):
            continue
        # Tests and scripts may alter evidence generation; unknown or shared
        # implementation paths are never silently assigned to a narrow domain.
        matched={k for k,pat in DOMAIN_PATTERNS.items() if re.search(pat,p)}
        if not matched:
            required.add("full")
        else:required.update(matched)
    return required
def expanded(profiles):
    s=set(profiles)
    if s & {"full","platform"}:s.update({"cards","markets","accounting","platform","full"})
    if "accounting" in s:s.add("cards")
    return s
