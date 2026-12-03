"""Pull GAIN 2026 submissions from the Kobo API into the tracker's feed (dashboard/data/gain2026.csv).

    KOBO_TOKEN=... python3 dashboard/tools/kobo_to_csv.py

Settings live in dashboard/kobo_config.json (server, form uid, question names); the API token comes
only from the KOBO_TOKEN environment variable (a GitHub secret in the scheduled job), never from a file.

One output row per GAIN example. If the form has a repeat group for examples (one questionnaire,
several examples), set "examples_repeat" to the repeat's name; each repeat entry becomes a row and
inherits country, organisation and lead from the questionnaire. Answers to select questions are
written as their labels (read from the form itself), several answers joined with ";".

To fill in kobo_config.json, list the form's questions (names, types, labels; never any answers):

    KOBO_TOKEN=... python3 dashboard/tools/kobo_to_csv.py --describe <server> <form uid>

For a dry run without Kobo, KOBO_FILES=<dir> reads <dir>/asset.json and <dir>/data.json instead.

Personal data: the output is published on a public page, so only the columns below ever leave
Kobo. Since 3 December 2026 that includes each example's description (PRO13), cleaned: email
addresses, phone numbers and web addresses are removed and long texts are cut to 600 characters. Nothing about the person who filled in the form is read: no respondent name, email, phone,
position, Kobo username (_submitted_by), device id or location. The response id is a one-way hash of
the Kobo id, and email addresses and phone numbers typed into a title are blanked out.
"""
import csv, hashlib, json, os, pathlib, re, ssl, sys, urllib.request


def tls_context():
    """Verified HTTPS. The python.org macOS build has no certificate list of its own: use certifi
    if installed, else the system's bundle."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        for f in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt"):
            if os.path.exists(f):
                return ssl.create_default_context(cafile=f)
    return ssl.create_default_context()

HERE = pathlib.Path(__file__).resolve().parents[1]
CFG = json.loads((HERE / "kobo_config.json").read_text(encoding="utf-8"))
OUT = HERE / "data" / "gain2026.csv"
# questions whose name looks like respondent contact details are refused even if mapped by mistake
PERSONAL = re.compile(r"(^|_)(name_?resp|respondent|focal|contact|e?mail|phone|tel|mobile|whatsapp|position|job_?title|first_?name|last_?name|surname|full_?name)(_|$)", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE = re.compile(r"\+?\d[\d ()./-]{7,}\d")
URL = re.compile(r"(https?://|www\.)\S+", re.I)
COLUMNS = ["response_id", "submitted_at", "kind", "country", "organisation", "lead", "title",
           "recommendations", "data_source", "population_groups", "phase", "coverage", "description", "survey", "reported_before", "possible_duplicate",
           "repeat_reason", "repeat_caveat", "repeat_suggested", "repeat_checked", "scope_hint", "scope_reason"]


def get(url):
    req = urllib.request.Request(url, headers={"Authorization": "Token " + os.environ["KOBO_TOKEN"], "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60, context=tls_context()) as r:
        return json.load(r)


def load(uid=None):
    files = os.environ.get("KOBO_FILES")
    if files:
        d = pathlib.Path(files)
        return json.loads((d / "asset.json").read_text()), json.loads((d / "data.json").read_text())["results"]
    base = CFG["server"].rstrip("/") + "/api/v2/assets/" + (uid or CFG["asset_uid"])
    asset = get(base + "/?format=json")
    rows, url = [], base + "/data/?format=json&limit=1000"
    while url:  # the API pages its results
        page = get(url)
        rows += page["results"]
        url = page.get("next")
    return asset, rows


def forms():
    """(asset, submissions, survey tag) for the GAIN form and every extra form in kobo_config.json
    ("extra_forms": same GAIN questions, e.g. the UN-ESCWA version). An extra form that cannot be read
    is skipped with a warning: it never blocks the main feed."""
    out = [(*load(), "")]
    if os.environ.get("KOBO_FILES"):
        return out
    for f in CFG.get("extra_forms", []):
        try:
            out.append((*load(f["asset_uid"]), f.get("survey", "")))
        except Exception as e:
            print(f"extra form {f.get('survey') or f['asset_uid']} skipped: {e}")
    return out


def english(asset):
    """index of the English labels in the form's translations (0 when the form has one language).
    The UN-ESCWA form lists Arabic first; the feed always carries the English choice labels."""
    for i, name in enumerate(asset.get("content", {}).get("translations") or []):
        if name and re.search(r"english|\(en\)", str(name), re.I):
            return i
    return 0


def pick(label, i, fallback=""):
    """a question's or choice's label in translation i, else the first one given"""
    if not isinstance(label, list):
        return label or fallback
    return (label[i] if i < len(label) and label[i] else next((x for x in label if x), "")) or fallback


def label_maps(asset, base=None):
    """question name -> {choice name: label}, from the deployed form. With `base` (the main form's map),
    a choice the main form also has takes the main form's label, so both surveys read the same in the feed."""
    content = asset.get("content", {})
    en = english(asset)
    lists = {}
    for c in content.get("choices", []):
        lists.setdefault(c["list_name"], {})[c["name"]] = pick(c.get("label"), en, c["name"])
    q = {}
    for s in content.get("survey", []):
        ln = s.get("select_from_list_name")
        if ln and "name" in s:
            q[s["name"]] = {**lists.get(ln, {}), **{k: v for k, v in (base or {}).get(s["name"], {}).items() if k in lists.get(ln, {})}}
    return q


BLOCKED = set(CFG.get("blocked_groups", []))


def find(obj, names):
    """First non-empty answer among `names` (a name or a list of names). Kobo keys carry their group
    path ("grp_a/grp_b/question"), so match on the last part; keys inside a blocked group (the
    respondent's contact details) are never read."""
    for name in ([names] if isinstance(names, str) else names or []):
        for k, v in obj.items():
            parts = k.split("/")
            if BLOCKED.intersection(parts[:-1]):
                continue
            if (k == name or parts[-1] == name) and v not in (None, ""):
                return name, v
    return None, None


def as_text(value, question, labels):
    if value is None:
        return ""
    if isinstance(value, list):
        return ";".join(as_text(v, question, labels) for v in value)
    value = str(value).strip()
    choices = labels.get(question)
    if choices:  # select_one / select_multiple: space-separated choice names
        return ";".join(choices.get(v, v) for v in value.split())
    return value


def scrub(text):
    text = EMAIL.sub("[email removed]", text)
    # a phone number has 9+ digits; year ranges such as 2021-2025 (8 digits) stay
    return PHONE.sub(lambda m: "[phone removed]" if sum(c.isdigit() for c in m.group()) >= 9 else m.group(), text)


def clean_description(t, limit=600):
    """a description for the public page: no emails, phone numbers or web addresses, one paragraph, at most `limit` characters"""
    t = URL.sub("[link removed]", scrub(t or ""))
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > limit:
        t = t[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:") + " …"
    return t


def tidy_title(t):
    """a title typed as Words+Joined+By+Plus (copied from a URL) reads as words"""
    return t.replace("+", " ") if t and " " not in t and "+" in t else t


def anon_id(s):
    raw = str(s.get("_uuid") or s.get("_id"))
    return "R-" + hashlib.sha256(("gain2026:" + raw).encode()).hexdigest()[:10]


def describe(server, uid):
    CFG["server"], CFG["asset_uid"] = server, uid
    base = server.rstrip("/") + "/api/v2/assets/" + uid
    asset = get(base + "/?format=json")
    print(f"Form: {asset.get('name')}  ·  {asset.get('deployment__submission_count', '?')} submissions so far\n")
    path = []
    for q in asset.get("content", {}).get("survey", []):
        t = q.get("type", "")
        if t in ("begin_group", "begin_repeat"):
            path.append(q.get("name", ""))
            print(f"{'  ' * (len(path) - 1)}[{'REPEAT' if t == 'begin_repeat' else 'group'}] {q.get('name')}")
            continue
        if t in ("end_group", "end_repeat"):
            path and path.pop()
            continue
        if "name" not in q or t in ("note", "start", "end", "today", "deviceid", "calculate"):
            continue
        lab = q.get("label", [""])
        lab = (lab[0] if isinstance(lab, list) and lab else lab) or ""
        flag = "   <- personal, not used" if PERSONAL.search(q["name"]) else ""
        print(f"{'  ' * len(path)}{q['name']}  ({t})  {str(lab)[:80]}{flag}")


def blocked_questions(asset):
    """names of every question inside a blocked group of the form"""
    names, path = set(), []
    for q in asset.get("content", {}).get("survey", []):
        t = q.get("type", "")
        if t in ("begin_group", "begin_repeat"):
            path.append(q.get("name", "")); continue
        if t in ("end_group", "end_repeat"):
            path and path.pop(); continue
        if BLOCKED.intersection(path) and "name" in q:
            names.add(q["name"])
    return names


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--describe":
        return describe(sys.argv[2], sys.argv[3])
    if not os.environ.get("KOBO_FILES") and (not os.environ.get("KOBO_TOKEN") or CFG["asset_uid"].startswith("FILL-IN")):
        print("Kobo not configured yet (KOBO_TOKEN or asset_uid missing): the page stays on demo data.")
        return
    F = CFG["fields"]
    mapped = {q for v in F.values() for q in ([v] if isinstance(v, str) else v)}
    mapped |= {CFG["lead"].get("respondent_type"), CFG["lead"].get("example_lead"), CFG.get("no_country_scope", {}).get("field")}
    mapped.discard(None)
    bad = {q for q in mapped if PERSONAL.search(q)}
    if bad:
        sys.exit(f"Refusing: these questions look like respondent details and would go public: {sorted(bad)}")
    out, n_sub, main_labels = [], 0, None
    seen = {}  # per survey: submissions read, and skipped as "Not approved" in Kobo
    private = {}  # description and partners per example, for the scope hint only: read here, never written out
    for asset, subs, survey in forms():
        bad = mapped & blocked_questions(asset)
        if bad:
            sys.exit(f"Refusing: these questions sit in a blocked group ({sorted(BLOCKED)}): {sorted(bad)}")
        labels = label_maps(asset, main_labels)
        main_labels = main_labels or labels
        L, scope = CFG["lead"], CFG.get("no_country_scope", {})
        combine = set(CFG.get("combine", []))
        skip = set(CFG.get("skip_validation_status", []))

        def text(objs, key):
            names = F.get(key)
            names = [names] if isinstance(names, str) else names
            vals = []
            for q in names:
                for o in objs:
                    _, v = find(o, q)
                    if v is not None:
                        vals.append(scrub(as_text(v, q, labels)))
                        break
                if vals and key not in combine:
                    break
            return ";".join(dict.fromkeys(x for v in vals for x in v.split(";") if x))

        tally = seen.setdefault(survey or "GAIN 2026", {"read": 0, "not_approved": 0})
        for s in subs:
            tally["read"] += 1
            if (s.get("_validation_status") or {}).get("uid") in skip:
                tally["not_approved"] += 1
                continue
            n_sub += 1
            t = s.get("_submission_time") or s.get("end") or ""
            _, rtype = find(s, L["respondent_type"])
            resp_country_led = rtype in L["country_led"]
            base = {
                "response_id": anon_id(s),
                "submitted_at": t if t.endswith("Z") or "+" in t else t + "Z",
                "organisation": text([s], "organisation"), "survey": survey,
            }
            examples = find(s, CFG["examples_repeat"])[1] or []
            if not examples:  # a response that reports no new example still counts as a response
                out.append({**base, "kind": "response", "lead": "Country-led" if resp_country_led else "Institution-led",
                            "country": text([s], "country") if resp_country_led else ""})
                continue
            for i, ex in enumerate(examples):
                _, elead = find(ex, L.get("example_lead"))
                country_led = True if elead in L.get("example_country_led", []) else False if elead in L.get("example_institution_led", []) else resp_country_led
                _, sc = find(ex, scope.get("field"))
                if sc in scope.get("codes", []):
                    country = ""  # a global or regional example
                else:
                    # the example's own country; the respondent's country only for national institutions
                    country = text([ex], "country") or (text([s], "country") if resp_country_led else "")
                if not {"PRO13", "PRO18"} & blocked_questions(asset):
                    private[len(out)] = " ".join(scrub(str(find(ex, q)[1] or "")) for q in ("PRO13", "PRO18"))
                out.append({**base, "kind": "example",
                            "lead": "Country-led" if country_led else "Institution-led",
                            "country": country,
                            "title": tidy_title(text([ex], "title")) or f"Example {i + 1}",
                            "recommendations": text([ex], "recommendations"),
                            "data_source": text([ex], "data_source"),
                            "population_groups": text([ex], "population_groups"),
                            "phase": text([ex], "phase") if "phase" in F else "",
                            "coverage": text([ex], "coverage") if "coverage" in F else "",
                            "description": clean_description(text([ex], "description")) if "description" in F else ""})
    private = {id(out[i]): t for i, t in private.items()}
    out.sort(key=lambda r: r["submitted_at"])
    # hints for checking: looks like an example from GAIN 2023-2025, or one another 2026 response gave
    try:
        sys.path.insert(0, str(HERE / "tools"))
        from repeats import Matcher
        Matcher().tag(out)
    except Exception as e:  # never block the publish over the hints
        print("repeat check skipped:", e)
    # hint: an institution-led example that may fall outside GAIN (the organisation's own operational data)
    try:
        from scope_hint import tag as scope_tag
        print("scope hints:", scope_tag(out, private))
    except Exception as e:
        print("scope hint skipped:", e)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(OUT, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, restval="")
        w.writeheader()
        w.writerows(out)
    n_ex = sum(r["kind"] == "example" for r in out)
    # when the data was taken from Kobo, so the page can say how fresh it is
    import datetime as _dt
    (OUT.parent / "gain2026_meta.json").write_text(json.dumps({
        "pulled_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "responses": n_sub, "examples": n_ex, "by_survey": seen}), encoding="utf-8")
    for k, v in seen.items():
        print(f"{k}: {v['read']} submissions in Kobo, {v['not_approved']} skipped as Not approved")
    print(f"{n_ex} examples from {n_sub} responses -> {OUT.relative_to(HERE.parent)}")


if __name__ == "__main__":
    main()
