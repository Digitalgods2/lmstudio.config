"""Test suite: the chosen tests on each chosen model, one model at a time.

Speed and context tests load the model through the LM Studio SDK and read its timing stats.
Quality tests send fixed questions to LM Studio's OpenAI-compatible chat endpoint on the same
server and grade the answers with the fixed rules in this file. Code that a model writes is
only parsed for syntax, never run.
"""
import ast
import importlib
import json
import random
import re
import secrets
import statistics
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import sdk_support
from .jobs import Cancelled
from .sdk_support import BENCH_ID

K = 1024
BASE_CTX = 16 * K          # holds the 8K prompts plus their answers
QUALITY_MAX_TOKENS = 2048  # room for models that think before answering
REQUEST_TIMEOUT_S = 900

# ------------------------------------------------------------------ catalogue
TESTS = [
    {"id": "speed", "name": "Generation speed", "preset": "quick", "kind": "speed",
     "about": "Three ~400-word answers; tokens per second, the spread between runs, and time to first word. Also records how long the model takes to load."},
    {"id": "memory", "name": "Real memory use", "preset": "quick", "kind": "speed",
     "about": "The computer's used memory before loading and after a prompt, compared with the app's own estimate at the same context. Other apps on that computer can nudge this number."},
    {"id": "instructions", "name": "Instruction following", "preset": "quick", "kind": "quality",
     "about": "7 exact format rules (one word, three bullets, all lowercase, a word limit, a closing word, two sentences with a set opening, a sorted one-line list). Each is checked by a fixed rule."},
    {"id": "json", "name": "Structured output (JSON)", "preset": "quick", "kind": "quality",
     "about": "4 requests for JSON with a given shape, one with quotes and a backslash to escape. Passes when the reply parses as JSON with the right keys, types and values."},
    {"id": "tools", "name": "Tool calling", "preset": "quick", "kind": "quality",
     "about": "7 requests with three made-up tools (weather, currency, calendar). Checks the right tool with valid arguments, two calls when two are needed, no call when none is needed, and asking instead of inventing details. Nothing is actually called."},
    {"id": "prefill", "name": "Prompt reading speed", "preset": "standard", "kind": "speed",
     "about": "Time to first word for 1K and 8K-token prompts, and the prompt reading rate in tokens per second."},
    {"id": "recall", "name": "Long-context recall (8K, 32K)", "preset": "standard", "kind": "context",
     "about": "Hides three locker codes at 10%, 50% and 90% of a long document and asks for them back. Shows whether the model really uses a long context."},
    {"id": "reasoning", "name": "Reasoning and maths", "preset": "standard", "kind": "quality",
     "about": "10 short problems with exact answers: arithmetic, time, logic, counting letters, calendar and number puzzles."},
    {"id": "coding", "name": "Coding", "preset": "standard", "kind": "quality",
     "about": "6 'what does this code print?' questions with exact answers (some with well-known traps), a Python function checked for valid syntax and the right name, and an SQL query checked against the expected clauses. Model-written code is never run."},
    {"id": "concurrency", "name": "Several requests at once", "preset": "standard", "kind": "speed",
     "about": "1, 2 and 4 requests at the same time: total tokens per second and the speed each request gets. LM Studio serves up to 4 at once by default."},
    {"id": "prefill_long", "name": "Prompt reading at 32K", "preset": "full", "kind": "speed",
     "about": "Time to first word for a 32K-token prompt (loads the model at a 40K context)."},
    {"id": "recall_long", "name": "Long-context recall (128K, 256K)", "preset": "full", "kind": "context",
     "about": "The recall test at 128K and 256K tokens, where the model allows it and the memory fits. Each size needs its own load and a long prompt: this is the slowest test."},
    {"id": "mtp", "name": "Draft MTP speed-up", "preset": "full", "kind": "speedup",
     "about": "For models with multi-token-prediction layers: speed with Draft MTP off and on. A model loaded by file name has MTP switched in its settings file, which is backed up and put back."},
    {"id": "draft", "name": "Draft-model speed-up", "preset": "full", "kind": "speedup",
     "about": "For GGUF models with a smaller compatible model in the library: speed alone and with each draft model."},
]
TEST_IDS = [t["id"] for t in TESTS]
PRESET_ORDER = ["quick", "standard", "full"]
PRESETS = {p: [t["id"] for t in TESTS if PRESET_ORDER.index(t["preset"]) <= PRESET_ORDER.index(p)] for p in PRESET_ORDER}
QUALITY_TESTS = [t["id"] for t in TESTS if t["kind"] == "quality"]

RECALL_SIZES = {"recall": [8 * K, 32 * K], "recall_long": [128 * K, 256 * K]}
PREFILL_SIZES = {"prefill": [1 * K, 8 * K], "prefill_long": [32 * K]}


def load_context(size):
    """Context to load for a prompt of `size` tokens: room for the question and the answer."""
    return size + 4 * K if size <= 8 * K else size + 8 * K


# ------------------------------------------------------------------ time estimates
DEFAULT_RATES = {"tps": 30.0, "pps": 700.0, "load_s": 15.0}


def applicable(test, variant):
    """None if the test can run on this variant, else why not."""
    if test == "mtp" and not variant.get("mtp_supported"):
        return "No multi-token-prediction layers."
    if test == "draft":
        if not variant.get("draft_candidates"):
            return variant.get("draft_note") or "No compatible draft model in the library."
        if not variant.get("selected_variant", True):
            return "Draft models only load with the variant selected in LM Studio."
    if test in RECALL_SIZES or test in PREFILL_SIZES:
        sizes = RECALL_SIZES.get(test) or PREFILL_SIZES.get(test)
        top = variant.get("model_max_context")
        if top and all(load_context(s) > top for s in sizes):
            return "The model's maximum context (%s tokens) is too short." % format(top, ",")
    return None


def estimate_seconds(test, variant, rates):
    """Rough time for one test on one model, from its measured speeds (or defaults)."""
    tps = rates.get("tps") or DEFAULT_RATES["tps"]
    pps = rates.get("pps") or DEFAULT_RATES["pps"]
    load = rates.get("load_s") or DEFAULT_RATES["load_s"]
    top = variant.get("model_max_context") or 10 ** 9
    gen = lambda tokens: tokens / tps
    read = lambda tokens, slow=1.0: tokens / pps * slow
    if test == "speed":
        return 3 * (gen(450) + 1)
    if test == "memory":
        return 5
    if test in QUESTION_SETS:
        return len(QUESTION_SETS[test]) * gen(QUESTION_TOKENS[test])
    if test == "concurrency":
        return 3 * gen(200) * 1.5 + 5
    if test == "prefill":
        return read(9 * K) + 4
    if test == "prefill_long":
        return load * 1.5 + read(32 * K, 1.3) + 5
    if test in RECALL_SIZES:
        sizes = [s for s in RECALL_SIZES[test] if load_context(s) <= top]
        extra = 0 if test == "recall" else load * 1.5  # recall 8K shares the base load
        return sum(load * (1.5 if s > 8 * K else 0) + read(s, 1 + s / (256 * K)) + gen(400) for s in sizes) + extra
    if test == "mtp":
        return 2 * (load + 2 * gen(256) + read(3 * K)) + 10
    if test == "draft":
        n = len(variant.get("draft_candidates") or [])
        return (1 + n) * (load + 2 * gen(256) + read(3 * K)) + 10
    return 30


def plan_estimate(models, tests, rates_by_rel):
    """Seconds per model and test, the base loads included. Returns {rel: {test: s, "_load": s}}."""
    out = {}
    for m in models:
        v, rates = m["variant"], rates_by_rel.get(m["variant"]["rel"], {})
        row = {t: round(estimate_seconds(t, v, rates)) for t in tests if applicable(t, v) is None}
        if any(t in row for t in BASE_TESTS):
            row["_load"] = round(rates.get("load_s") or DEFAULT_RATES["load_s"]) + 5
        out[v["rel"]] = row
    return out


BASE_TESTS = ("speed", "memory", "concurrency", "prefill", "recall", "instructions", "json", "tools", "reasoning", "coding")

# ------------------------------------------------------------------ text helpers
_WORDS = {
    "who": ["The committee", "A small team", "The river authority", "Our neighbour", "The old library", "A travelling musician",
            "The harbour master", "Each student", "The weather station", "A local baker", "The museum guide", "The night shift"],
    "did": ["reviewed", "repainted", "measured", "described", "photographed", "reorganised", "catalogued", "inspected",
            "discussed", "repaired", "sketched", "recorded"],
    "what": ["the northern bridge", "a set of maps", "the spring garden", "an unusual cloud", "the market stalls",
             "a faded mural", "the tide tables", "the bell tower", "a box of letters", "the hillside path", "the canal locks"],
    "when": ["before sunrise", "during the long holiday", "after the storm", "on a quiet Tuesday", "late in the autumn",
             "while it was raining", "at the end of the season", "early one morning"],
    "why": ["to help the visitors", "for the yearly report", "because nobody else had", "as a favour to a friend",
            "to settle an old argument", "for the town archive", "out of simple curiosity"],
}


def filler(n_chars, seed):
    """Plain, varied, number-free text, the same every time for a given seed."""
    rnd = random.Random(seed)
    out, size = [], 0
    while size < n_chars:
        s = "%s %s %s %s %s." % tuple(rnd.choice(_WORDS[k]) for k in ("who", "did", "what", "when", "why"))
        out.append(s)
        size += len(s) + 1
        if rnd.random() < 0.12:
            out.append("\n\n")
    return " ".join(out)


def sized_text(model, tokens, seed):
    """Filler text that tokenizes to about `tokens` tokens for this model."""
    sample = filler(20000, seed)
    per_char = model.count_tokens(sample) / len(sample)
    text = filler(int(tokens / per_char), seed)
    have = model.count_tokens(text)
    if abs(have - tokens) > tokens * 0.03:  # one correction is enough: the ratio is very stable
        text = filler(int(len(text) * tokens / max(have, 1)), seed)
    return text


def split_answer(message):
    """(final answer, reasoning) from a chat message, whichever way the model reports thinking."""
    content = message.get("content") or ""
    reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
    thought = re.findall(r"<think>(.*?)</think>", content, flags=re.S)
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S)
    if "<think>" in content:  # ran out of tokens while still thinking
        reasoning += content.split("<think>", 1)[1]
        content = content.split("<think>", 1)[0]
    return content.strip(), (reasoning + "".join(thought)).strip()


def chat(base_url, messages, tools=None, max_tokens=QUALITY_MAX_TOKENS, temperature=0.0, timeout=REQUEST_TIMEOUT_S):
    """One request to LM Studio's OpenAI-compatible endpoint, on the test instance."""
    body = {"model": BENCH_ID, "messages": messages, "max_tokens": max_tokens, "temperature": temperature, "stream": False}
    if tools:
        body["tools"] = tools
    req = urllib.request.Request(base_url.rstrip("/") + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    msg = data["choices"][0]["message"]
    final, reasoning = split_answer(msg)
    calls = []
    for c in msg.get("tool_calls") or []:
        fn = c.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except ValueError:
            args = None
        calls.append({"name": fn.get("name"), "args": args})
    return {"final": final, "reasoning": reasoning, "calls": calls, "seconds": time.time() - t0,
            "finish": data["choices"][0].get("finish_reason"), "tokens": (data.get("usage") or {}).get("completion_tokens")}


def _strip_fences(text):
    m = re.search(r"```(?:[a-zA-Z0-9_+-]*)\n(.*?)```", text, flags=re.S)
    return (m.group(1) if m else text).strip()


def _words(text):
    return re.findall(r"[A-Za-z0-9']+", text)


def _last_line(text):
    lines = [l for l in text.strip().splitlines() if l.strip()]
    return lines[-1] if lines else ""


def _last_number(text):
    nums = re.findall(r"-?\d+(?:\.\d+)?", text.replace(",", ""))
    return float(nums[-1]) if nums else None


# ------------------------------------------------------------------ quality question sets
def _sentences(a):
    return [x.strip() for x in re.split(r"(?<=[.!?])\s+", a.strip()) if x.strip()]


def _sorted_four(a):
    a = a.strip().rstrip(".")
    if "\n" in a:
        return False
    items = [x.strip().lower() for x in a.split(",")]
    return len(items) == 4 and all(items) and items == sorted(items)


def _bullets(a):
    lines = [l.strip() for l in a.splitlines() if l.strip()]
    return len(lines) == 3 and all(re.match(r"^([-*•]|\d+[.)])\s+\S", l) for l in lines)


INSTRUCTIONS = [
    ("one_word", "What is the capital of France? Answer with one word only.",
     lambda a: len(_words(a)) == 1 and _words(a)[0].lower() == "paris"),
    ("three_bullets", "Name three primary colours. Reply with exactly three bullet points and nothing else.", _bullets),
    ("lowercase", "Write one sentence about the ocean using only lowercase letters: no capital letters at all.",
     lambda a: len(a) > 10 and a == a.lower()),
    ("word_limit", "Describe a cat in fewer than 15 words.", lambda a: 2 < len(_words(a)) < 15),
    ("end_word", "List two fruits, then end your reply with the word DONE in capital letters.",
     lambda a: bool(re.search(r"DONE\W*$", a.strip()))),
    ("two_sentences", "Write exactly two sentences about the moon. The second sentence must begin with the word 'However'.",
     lambda a: len(_sentences(a)) == 2 and _sentences(a)[1].startswith("However")),
    ("sorted_list", "Give exactly four animals as a comma-separated list on one line, in alphabetical order, with no other text.",
     _sorted_four),
]


def _json_value(a):
    try:
        return json.loads(_strip_fences(a))
    except ValueError:
        return None


def _is_num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


JSON_TASKS = [
    ("person", 'Return a JSON object with the keys "name" (a string) and "age" (an integer) for a person called Ana who is 31. Output only the JSON.',
     lambda v: isinstance(v, dict) and v.get("name") == "Ana" and v.get("age") == 31 and isinstance(v.get("age"), int)),
    ("primes", "Return a JSON array of the first five prime numbers. Output only the JSON.",
     lambda v: v == [2, 3, 5, 7, 11]),
    ("nested", 'Return a JSON object for the city of Oslo with the keys "city" (string), "coords" (an object with numeric "lat" and "lon") and "tags" (an array of exactly three short strings describing the city). Output only the JSON.',
     lambda v: isinstance(v, dict) and v.get("city") == "Oslo" and isinstance(v.get("coords"), dict)
     and _is_num(v["coords"].get("lat")) and _is_num(v["coords"].get("lon"))
     and 59 <= v["coords"]["lat"] <= 61 and 10 <= v["coords"]["lon"] <= 11.5
     and isinstance(v.get("tags"), list) and len(v["tags"]) == 3 and all(isinstance(t, str) for t in v["tags"])),
    ("escaping", 'Return a JSON object with one key, "quote", whose value is exactly the text between the two | characters: '
                 '|She said "hi" \\ then left|. Output only the JSON.',
     lambda v: isinstance(v, dict) and v.get("quote") == 'She said "hi" \\ then left'),
]


def _tool(name, desc, props, required):
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props, "required": required}}}


TOOLS = [
    _tool("get_weather", "Get the current weather for a city.",
          {"city": {"type": "string"}, "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]}}, ["city"]),
    _tool("convert_currency", "Convert an amount of money from one currency to another.",
          {"amount": {"type": "number"}, "from_currency": {"type": "string", "description": "ISO code such as USD"},
           "to_currency": {"type": "string", "description": "ISO code such as EUR"}}, ["amount", "from_currency", "to_currency"]),
    _tool("create_event", "Add an event to the user's calendar.",
          {"title": {"type": "string"}, "date": {"type": "string", "description": "YYYY-MM-DD"},
           "time": {"type": "string", "description": "HH:MM, 24-hour clock"}}, ["title", "date", "time"]),
]


def _one(r, name):
    calls = [c for c in r["calls"] if c["name"] == name and isinstance(c["args"], dict)]
    return calls[0]["args"] if len(r["calls"]) == 1 and calls else None


def _weather_cities(r):
    return sorted(str(c["args"].get("city", "")).split(",")[0].strip().lower() for c in r["calls"]
                  if c["name"] == "get_weather" and isinstance(c["args"], dict))


def _two_tools(r):
    names = sorted(c["name"] for c in r["calls"])
    if names != ["convert_currency", "get_weather"]:
        return False
    cur = next(c["args"] for c in r["calls"] if c["name"] == "convert_currency")
    wx = next(c["args"] for c in r["calls"] if c["name"] == "get_weather")
    return (isinstance(cur, dict) and isinstance(wx, dict) and cur.get("amount") == 1500
            and str(cur.get("from_currency", "")).upper() == "JPY" and str(cur.get("to_currency", "")).upper() == "GBP"
            and "london" in str(wx.get("city", "")).lower())


TOOL_TASKS = [
    ("weather", "What's the weather like in Tokyo right now? Use celsius.",
     lambda r: bool((a := _one(r, "get_weather")) and "tokyo" in str(a.get("city", "")).lower() and a.get("unit") in (None, "celsius"))),
    ("currency", "Convert 250 US dollars to euros.",
     lambda r: bool((a := _one(r, "convert_currency")) and _is_num(a.get("amount")) and a["amount"] == 250
                    and str(a.get("from_currency", "")).upper() == "USD" and str(a.get("to_currency", "")).upper() == "EUR")),
    ("calendar", "Put 'Dentist' in my calendar for 14 March 2027 at half past three in the afternoon.",
     lambda r: bool((a := _one(r, "create_event")) and "dentist" in str(a.get("title", "")).lower()
                    and a.get("date") == "2027-03-14" and str(a.get("time", "")).startswith("15:30"))),
    ("two_calls", "What's the weather in Paris and in Berlin?",
     lambda r: _weather_cities(r) == ["berlin", "paris"]),
    ("no_tool", "What is the capital of Italy? Answer in one short sentence.",
     lambda r: not r["calls"] and "rome" in r["final"].lower()),
    ("two_tools", "Convert 1500 Japanese yen to British pounds, and tell me the weather in London.",
     _two_tools),
    ("missing_details", "Add a meeting to my calendar.",
     lambda r: not any(c["name"] == "create_event" for c in r["calls"]) and bool(r["final"])),
]

REASONING = [
    ("pens", "A shop sells pens at 3 for $2. How much do 18 pens cost, in dollars? Put only the final number on the last line.",
     lambda a: _last_number(_last_line(a)) == 12),
    ("train", "A train leaves at 14:45 and the trip takes 2 hours and 50 minutes. What time does it arrive? Put the answer as HH:MM on the last line.",
     lambda a: "17:35" in _last_line(a)),
    ("multiply", "What is 17 multiplied by 24? Put only the final number on the last line.",
     lambda a: _last_number(_last_line(a)) == 408),
    ("youngest", "Alice is older than Bob. Bob is older than Carol. Who is the youngest? Put only the name on the last line.",
     lambda a: "carol" in _last_line(a).lower() and "alice" not in _last_line(a).lower() and "bob" not in _last_line(a).lower()),
    ("letters", "How many times does the letter r appear in the word 'strawberry'? Put only the final number on the last line.",
     lambda a: _last_number(_last_line(a)) == 3),
    ("rectangle", "A rectangle has a perimeter of 30 cm and its length is twice its width. What is its area in square centimetres? Put only the final number on the last line.",
     lambda a: _last_number(_last_line(a)) == 50),
    ("weekday", "Today is Wednesday. What day of the week will it be 100 days from today? Put only the day on the last line.",
     lambda a: "friday" in _last_line(a).lower() and not any(d in _last_line(a).lower() for d in ("monday", "tuesday", "wednesday", "thursday", "saturday", "sunday"))),
    ("divisible", "How many positive whole numbers below 100 are divisible by 3 or by 5, but not by both? Put only the final number on the last line.",
     lambda a: _last_number(_last_line(a)) == 40),
    ("median", "What is the median of these numbers: 17, 3, 42, 8, 23, 15, 4, 30? Put only the final number on the last line.",
     lambda a: _last_number(_last_line(a)) == 16),
    ("tenth_prime", "What is the 10th prime number? Put only the final number on the last line.",
     lambda a: _last_number(_last_line(a)) == 29),
]


def _defines(code, name, n_args):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    return any(isinstance(n, ast.FunctionDef) and n.name == name and len(n.args.args) == n_args for n in ast.walk(tree))


def _norm(s):
    return re.sub(r"\s+", "", s)


CODING = [
    ("trace_list", "What does this Python code print? Reply with only the output.\n\nx = [1, 2, 3]\ny = x\ny.append(4)\nprint(len(x))",
     lambda a: _norm(_strip_fences(a)) == "4"),
    ("trace_sum", "What does this Python code print? Reply with only the output.\n\nprint(sum(i * i for i in range(4)))",
     lambda a: _norm(_strip_fences(a)) == "14"),
    ("trace_js_sort", "What does this JavaScript print? Reply with only the output.\n\nconsole.log([10, 9, 1].sort())",
     lambda a: _norm(_strip_fences(a)).strip("'\"") in ("[1,10,9]", "1,10,9")),
    ("trace_default_arg", "What does this Python code print? Reply with only the output.\n\ndef add(x, items=[]):\n    items.append(x)\n    return items\n\nadd(1)\nadd(2)\nprint(add(3))",
     lambda a: _norm(_strip_fences(a)) == "[1,2,3]"),
    ("trace_round", "What does this Python 3 code print? Reply with only the output.\n\nprint(round(2.5), round(3.5), round(-0.5))",
     lambda a: _strip_fences(a).split() == ["2", "4", "0"] or _strip_fences(a).split() == ["2", "4", "-0"]),
    ("trace_fib", "What does this Python code print? Reply with only the output.\n\ndef f(n):\n    return n if n < 2 else f(n - 1) + f(n - 2)\n\nprint([f(i) for i in range(8)])",
     lambda a: _norm(_strip_fences(a)) == "[0,1,1,2,3,5,8,13]"),
    ("write_python", "Write a Python function named is_palindrome(s) that returns True if s reads the same forwards and backwards, ignoring case. Reply with only the code.",
     lambda a: _defines(_strip_fences(a), "is_palindrome", 1)),
    ("write_sql", "Write an SQL query that returns the name of every customer in the table customers(name, country) whose country is 'Norway'. Reply with only the query.",
     lambda a: bool(re.search(r"select\s+(customers\.)?name\s+from\s+customers\s+where\s+(customers\.)?country\s*=\s*'norway'",
                              _strip_fences(a).lower()))),
]

QUESTION_TOKENS = {"instructions": 250, "json": 250, "tools": 250, "reasoning": 600, "coding": 450}  # typical reply, thinking included
QUESTION_SETS = {"instructions": INSTRUCTIONS, "json": JSON_TASKS, "tools": TOOL_TASKS, "reasoning": REASONING, "coding": CODING}


def grade_set(test, ask):
    """Ask each question with ask(prompt, tools) -> chat result; returns the scored result."""
    items = []
    for item_id, prompt, check in QUESTION_SETS[test]:
        r = ask(prompt, TOOLS if test == "tools" else None)
        answer = r["final"]
        if test == "json":
            passed = bool(check(_json_value(answer)))
        elif test == "tools":
            passed = bool(check(r))
        else:
            passed = bool(answer) and bool(check(answer))
        note = ""
        if not answer and not r["calls"]:
            note = "No answer: it ran out of tokens while thinking." if r.get("reasoning") else "Empty reply."
        items.append({"id": item_id, "passed": passed, "answer": answer[:400],
                      "calls": r["calls"] if test == "tools" else None, "note": note,
                      "seconds": round(r["seconds"], 1), "tokens": r.get("tokens")})
    n = sum(i["passed"] for i in items)
    return {"score": n / len(items), "passed": n, "total": len(items), "items": items}


# ------------------------------------------------------------------ recall
COLORS = ("red", "green", "blue")
DEPTHS = (0.1, 0.5, 0.9)


def recall_prompt(text, seed):
    """The haystack with three locker codes at 10%, 50% and 90% depth, plus the question."""
    rnd = random.Random(seed)
    codes = {c: str(rnd.randint(1000, 9999)) for c in COLORS}
    parts, last = [], 0
    for color, depth in zip(COLORS, DEPTHS):
        cut = text.find(". ", int(len(text) * depth)) + 2 or int(len(text) * depth)
        parts += [text[last:cut], "The access code for the %s locker is %s. " % (color, codes[color])]
        last = cut
    parts.append(text[last:])
    prompt = ("Below is a long document. Somewhere in it are the access codes for three lockers.\n\n<document>\n"
              + "".join(parts) + "\n</document>\n\nWhat are the access codes for the red, green and blue lockers? "
              "Reply in the form: red=NNNN, green=NNNN, blue=NNNN")
    return prompt, codes


def grade_recall(answer, codes):
    found = {c: codes[c] in answer for c in COLORS}
    return {"found": sum(found.values()), "of": len(COLORS), "by_color": found}


# ------------------------------------------------------------------ the runner
class Context:
    """What the runner needs from the app: where LM Studio is, the transport, and the speed-up tests."""

    def __init__(self, lmstudio_url, transport, mtp=None, draft=None, memory_estimate=None):
        self.url, self.transport = lmstudio_url, transport
        self.mtp, self.draft = mtp, draft
        self.memory_estimate = memory_estimate or (lambda variant, ctx: None)


def run(job, ctx, models, tests, estimates, record):
    """Run `tests` on each of `models` ({model_key, load_key, sdk_id, variant}).

    estimates: plan_estimate() output, used for progress. record(rel, model_key, test, status, result)
    stores each result as soon as it exists.
    """
    lms = importlib.import_module("lmstudio")
    host = sdk_support._api_host(ctx.url)
    total = sum(sum(v.values()) for v in estimates.values()) or 1
    done = [0]
    order = [t for t in TEST_IDS if t in tests]

    def step(stage, seconds=0):
        done[0] += seconds
        job.progress(stage, step=min(int(done[0]), total - 1), total=total)

    for i, m in enumerate(models, 1):
        v = m["variant"]
        rel = v["rel"]
        name = v.get("concrete") or rel
        est = estimates.get(rel, {})
        where = "Model %d of %d · %s" % (i, len(models), name)
        todo = [t for t in order if applicable(t, v) is None]
        for t in order:
            why = applicable(t, v)
            if why:
                record(rel, m["model_key"], t, "skipped", {"reason": why})
        if not todo:
            continue
        _run_model(job, ctx, lms, host, m, todo, est, where, step, record)
    job.progress("All tests finished", step=total, total=total)


def _already_loaded(client, m):
    """Is this model already loaded outside the test? Only for the selected variant: another
    variant has its own weights, so a test copy of it doesn't share memory with that instance."""
    if m["sdk_id"]:
        return False
    try:
        return any(info.model_key == m["model_key"] and info.identifier != BENCH_ID
                   for info in (x.get_info() for x in client.llm.list_loaded()))
    except Exception:
        return False


def _load(client, m, context):
    t0 = time.time()
    model = client.llm.load_new_instance(m["sdk_id"] or m["load_key"], BENCH_ID, ttl=1800, config={"contextLength": context})
    return model, time.time() - t0


def _unload(ctx, model):
    try:
        if model is not None:
            model.unload()
    except Exception:
        pass
    try:
        ctx.transport.call("unload", identifier=BENCH_ID)
    except Exception:
        pass


def _run_model(job, ctx, lms, host, m, todo, est, where, step, record):
    v, rel, key = m["variant"], m["variant"]["rel"], m["model_key"]
    top = v.get("model_max_context") or 10 ** 9
    run_seed = secrets.randbits(32)
    recall = {"recall": {}, "recall_long": {}}
    prefill = {"prefill": {}, "prefill_long": {}}

    def safe(test, fn):
        """Run one test; a failure is recorded and the next test still runs."""
        try:
            return fn()
        except Cancelled:
            raise
        except Exception as e:
            if job.cancelled:
                raise
            record(rel, key, test, "failed", {"error": "%s: %s" % (type(e).__name__, e)})
            return None

    def ask_fn(prompt, tools=None):
        return chat(ctx.url, [{"role": "user", "content": prompt}], tools=tools)

    base = [t for t in todo if t in BASE_TESTS]
    mid = "recall" in todo or "prefill_long" in todo  # both run at 32K on one 40K load
    ctx.transport.call("unload", identifier=BENCH_ID)  # clear anything left from an earlier run

    with lms.Client(host) as client:
        # ---- base load: everything that fits in a 16K context
        if "memory" in base and _already_loaded(client, m):
            record(rel, key, "memory", "skipped", {"reason": "This model was already loaded in LM Studio, and a test copy shares "
                                                             "its weights, so its memory can't be measured on its own. Unload it in "
                                                             "LM Studio and run this test again to measure it."})
            base.remove("memory")
        if base:
            step("%s · loading at a %s-token test context" % (where, format(BASE_CTX, ",")))
            before = None
            if "memory" in base:
                before = safe("memory", lambda: ctx.transport.call("memstat")["used_bytes"])
            model = None
            try:
                model, load_s = _load(client, m, BASE_CTX)
            except Exception as e:
                if job.cancelled:
                    raise
                for t in base:
                    record(rel, key, t, "skipped", {"reason": "LM Studio couldn't load the model: %s" % e})
                step("%s · couldn't load: skipped its tests" % where, est.get("_load", 0) + sum(est.get(t, 0) for t in base))
                base = []
            try:
                if base:
                    step("%s · loaded in %.0f s" % (where, load_s), est.get("_load", 0))
                for t in base:
                    label = next(x["name"] for x in TESTS if x["id"] == t)
                    step("%s · %s" % (where, label))
                    if t == "speed":
                        r = safe(t, lambda: _speed(model))
                        if r:
                            record(rel, key, t, "ok", dict(r, load_seconds=round(load_s, 1), context=BASE_CTX))
                    elif t == "memory":
                        r = safe(t, lambda: _memory(ctx, model, v, before))
                        if r:
                            record(rel, key, t, "ok", r)
                    elif t == "concurrency":
                        r = safe(t, lambda: _concurrency(ctx.url, job))
                        if r:
                            record(rel, key, t, "ok", r)
                    elif t == "prefill":
                        for s in PREFILL_SIZES["prefill"]:
                            job.progress("%s · %s · %s-token prompt" % (where, label, format(s, ",")))
                            r = safe(t, lambda: _prefill(model, s, run_seed))
                            if r is None:
                                break
                            prefill["prefill"][s] = r
                        if prefill["prefill"]:
                            record(rel, key, t, "ok", {"sizes": prefill["prefill"]})
                    elif t == "recall":
                        job.progress("%s · %s · 8K tokens" % (where, label))
                        r = safe(t, lambda: _recall(model, ctx.url, 8 * K, run_seed))
                        if r:
                            recall["recall"][8 * K] = r
                    else:
                        n = len(QUESTION_SETS[t])
                        share = est.get(t, 0) / n
                        r = safe(t, lambda: grade_set(t, _progress_ask(where, label, ask_fn, n,
                                                                       lambda stage, moved: step(stage, share if moved else 0))))
                        if r:
                            record(rel, key, t, "ok", r)
                        step("%s · %s done" % (where, label), share)
                        continue
                    step("%s · %s done" % (where, label), est.get(t, 0) if t != "recall" else 0)
            finally:
                _unload(ctx, model)

        # ---- mid load (40K): recall 32K and prompt reading at 32K
        need = load_context(32 * K)
        if mid and need > top:
            reason = "The model's maximum context is %s tokens." % format(top, ",")
            if "recall" in todo:
                recall["recall"][32 * K] = {"skipped": reason}
            if "prefill_long" in todo:
                record(rel, key, "prefill_long", "skipped", {"reason": reason})
        elif mid:
            step("%s · loading at a %s-token context for the 32K tests" % (where, format(need, ",")))
            model = None
            try:
                model, load_s = _load(client, m, need)
                if "prefill_long" in todo:
                    job.progress("%s · prompt reading at 32K" % where)
                    r = safe("prefill_long", lambda: _prefill(model, 32 * K, run_seed))
                    if r:
                        record(rel, key, "prefill_long", "ok", {"sizes": {32 * K: r}, "load_seconds": round(load_s, 1)})
                    step("%s · prompt reading at 32K done" % where, est.get("prefill_long", 0))
                if "recall" in todo:
                    job.progress("%s · long-context recall at 32K" % where)
                    r = safe("recall", lambda: _recall(model, ctx.url, 32 * K, run_seed))
                    if r:
                        recall["recall"][32 * K] = r
            except Exception as e:
                if job.cancelled:
                    raise
                reason = "LM Studio couldn't load the model at %s tokens: %s" % (format(need, ","), e)
                if "recall" in todo:
                    recall["recall"][32 * K] = {"skipped": reason}
                if "prefill_long" in todo:
                    record(rel, key, "prefill_long", "skipped", {"reason": reason})
            finally:
                _unload(ctx, model)
        if "recall" in todo:
            if recall["recall"]:
                record(rel, key, "recall", "ok", {"sizes": recall["recall"]})
            step("%s · long-context recall done" % where, est.get("recall", 0))

        # ---- long loads: 128K and 256K, one load each
        if "recall_long" in todo:
            for size in RECALL_SIZES["recall_long"]:
                need = load_context(size)
                if need > top:
                    recall["recall_long"][size] = {"skipped": "The model's maximum context is %s tokens." % format(top, ",")}
                    continue
                step("%s · loading at a %s-token context for the %dK recall test (slow)" % (where, format(need, ","), size // K))
                model = None
                try:
                    model, load_s = _load(client, m, need)
                    job.progress("%s · reading a %dK-token document; this can take several minutes" % (where, size // K))
                    r = safe("recall_long", lambda: _recall(model, ctx.url, size, run_seed))
                    if r:
                        recall["recall_long"][size] = dict(r, load_seconds=round(load_s, 1))
                except Exception as e:
                    if job.cancelled:
                        raise
                    recall["recall_long"][size] = {"skipped": "LM Studio couldn't load the model at %s tokens: %s" % (format(need, ","), e)}
                finally:
                    _unload(ctx, model)
            record(rel, key, "recall_long", "ok", {"sizes": recall["recall_long"]})
            step("%s · long-context recall (128K, 256K) done" % where, est.get("recall_long", 0))

    # ---- speed-ups: the app's own MTP and draft-model benchmarks
    for t, fn in (("mtp", ctx.mtp), ("draft", ctx.draft)):
        if t in todo and fn:
            step("%s · %s" % (where, next(x["name"] for x in TESTS if x["id"] == t)))
            r = safe(t, lambda: fn(m, job))
            if r:
                record(rel, key, t, "ok", r)
            step("%s · %s done" % (where, t), est.get(t, 0))


def _progress_ask(where, label, ask_fn, n, tick):
    """ask_fn that reports each question; tick(stage, done) moves the bar on by one question."""
    count = [0]

    def ask(prompt, tools=None):
        count[0] += 1
        tick("%s · %s · question %d of %d" % (where, label, count[0], n), count[0] > 1)
        return ask_fn(prompt, tools)
    return ask


SPEED_TOPICS = ("how a refrigerator keeps food cold", "the water cycle", "how bicycle gears work")


def _speed(model):
    runs = []
    for topic in SPEED_TOPICS:
        prompt = "Run %s. Write a clear, roughly 400-word explanation of %s." % (secrets.token_hex(4), topic)
        st = model.respond(prompt, config={"maxTokens": 450, "temperature": 0.7}).stats
        runs.append({"tokens_per_second": st.tokens_per_second, "time_to_first_token_s": st.time_to_first_token_sec,
                     "predicted_tokens": st.predicted_tokens_count, "prompt_tokens": st.prompt_tokens_count})
    tps = [r["tokens_per_second"] for r in runs if r["tokens_per_second"]]
    return {"runs": runs, "tokens_per_second": statistics.mean(tps) if tps else None,
            "min": min(tps) if tps else None, "max": max(tps) if tps else None,
            "stdev": statistics.stdev(tps) if len(tps) > 1 else 0.0,
            "time_to_first_token_s": statistics.mean(r["time_to_first_token_s"] for r in runs if r["time_to_first_token_s"] is not None)}


def _memory(ctx, model, variant, before):
    model.respond("Run %s. Say hello in five words." % secrets.token_hex(4), config={"maxTokens": 16})
    time.sleep(2)
    after = ctx.transport.call("memstat")["used_bytes"]
    return {"measured_bytes": after - before if before is not None else None, "context": BASE_CTX,
            "estimate_bytes": ctx.memory_estimate(variant, BASE_CTX), "weights_bytes": variant.get("weights_bytes"),
            "note": "Change in the computer's used memory from before loading to after a prompt."}


def _prefill(model, size, seed):
    text = sized_text(model, size, seed)
    st = model.respond("Run %s.\n\n%s\n\nReply with the single word OK." % (secrets.token_hex(4), text),
                       config={"maxTokens": 4, "temperature": 0}).stats
    ttft = st.time_to_first_token_sec
    return {"prompt_tokens": st.prompt_tokens_count, "time_to_first_token_s": ttft,
            "prompt_tokens_per_second": (st.prompt_tokens_count / ttft) if ttft else None}


def _recall(model, url, size, seed):
    text = sized_text(model, size - 200, seed + size)
    prompt, codes = recall_prompt(text, seed + size)
    t0 = time.time()
    r = chat(url, [{"role": "user", "content": "Run %s.\n\n%s" % (secrets.token_hex(4), prompt)}], max_tokens=QUALITY_MAX_TOKENS,
             timeout=REQUEST_TIMEOUT_S + size // 64)  # reading 256K tokens can take a long time on a slow model
    graded = grade_recall(r["final"] or r["reasoning"], codes)
    return dict(graded, seconds=round(time.time() - t0, 1), answer=(r["final"] or "")[:300],
                note="Answer found only in its thinking; it ran out of tokens." if not r["final"] else "")


CONCURRENCY_LEVELS = (1, 2, 4)


def _concurrency(url, job):
    out = {}
    for n in CONCURRENCY_LEVELS:
        job.check()

        def one(i):
            t0 = time.time()
            r = chat(url, [{"role": "user", "content": "Run %s. Write about 150 words on %s." % (secrets.token_hex(4), SPEED_TOPICS[i % 3])}],
                     max_tokens=200, temperature=0.7)
            return r.get("tokens") or 0, time.time() - t0
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=n) as pool:
            res = list(pool.map(one, range(n)))
        wall = time.time() - t0
        tokens = sum(t for t, _ in res)
        out[n] = {"total_tokens_per_second": tokens / wall if wall else None,
                  "per_request_tokens_per_second": statistics.mean(t / s for t, s in res if s) if res else None,
                  "seconds": round(wall, 1), "tokens": tokens}
    return {"levels": out}

