"""Exercise the exact portable artifact in a fresh, offline Chromium document."""
import base64
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory


class VerificationUnavailable(RuntimeError):
    pass


def _browser():
    candidates = [os.environ.get("PVA_CHROMIUM"), shutil.which("chromium"), shutil.which("google-chrome"),
                  shutil.which("chromium-browser")]
    for location in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(location)
        if base:
            candidates.append(str(Path(base) / "Google/Chrome/Application/chrome.exe"))
            candidates.append(str(Path(base) / "Microsoft/Edge/Application/msedge.exe"))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise VerificationUnavailable("실행 검증용 Chromium이 필요합니다. PVA_CHROMIUM에 실행 파일 경로를 지정하세요.")


HARNESS = """<!doctype html><meta charset=utf-8><pre id="receipt"></pre>
<script>
const specimen=DATA, cases=CASES;
async function run(){
  const rows=[];
  for(const check of cases){
    try { localStorage.clear(); } catch {}
    const frame=document.createElement('iframe');
    const loaded=new Promise(resolve=>{frame.onload=resolve});
    frame.srcdoc=specimen; document.body.append(frame); await loaded;
    const doc=frame.contentDocument;
    const field=id=>doc.querySelector('[data-field="'+id+'"]');
    const read=e=>('value' in e && e.tagName!=='OUTPUT')?String(e.value):e.textContent;
    try{
      const fill=inputs=>{for(const {field:id,value} of inputs){
        const e=field(id); if(!e)throw Error('Missing input '+id);
        e.value=value;
        for(const name of ['input','change'])e.dispatchEvent(new frame.contentWindow.Event(name,{bubbles:true}));
      }};
      const click=index=>{
        const button=doc.querySelector('button[data-action="'+index+'"]');
        if(!button)throw Error('Missing action '+index);
        button.click();
        const issue=doc.querySelector('[role="alert"]');
        if(issue?.textContent.trim())throw Error('Action '+index+': '+issue.textContent.trim());
      };
      for(const step of (check.setup||[])){fill(step.inputs); click(step.action);}
      fill(check.inputs);
      const target=field(check.output);
      if(!target)throw Error('Missing output '+check.output);
      const before=read(target);
      click(check.action);
      rows.push({before:before.slice(0,4096),after:read(target).slice(0,4096)});
    }catch(e){rows.push({error:String(e.message).slice(0,300)})}
    frame.remove();
  }
  document.querySelectorAll('script').forEach(el=>el.remove());
  document.querySelector('#receipt').textContent=btoa(Array.from(new TextEncoder().encode(JSON.stringify(rows)),c=>String.fromCharCode(c)).join(''));
}
run();
</script>"""


def _matches(actual, expected):
    if expected == "":
        return actual == ""
    actual = " ".join(actual.split())
    expected = " ".join(expected.split())
    if not expected:
        return False
    number = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?"
    if re.fullmatch(number, expected):
        wanted = Decimal(expected.replace(",", ""))
        return any(Decimal(token.replace(",", "")) == wanted for token in re.findall(number, actual))
    return expected in actual


def verify_behavior(html, checks, spec):
    browser = _browser()
    # One fresh document per assertion. Inputs and expected values stay outside the artifact.
    literal = lambda item: json.dumps(item, ensure_ascii=True).replace("<", "\\u003c")
    script = HARNESS.replace("const specimen=DATA, cases=CASES;",
                             "const specimen=" + literal(html) + ", cases=" + literal(checks) + ";")
    with TemporaryDirectory(prefix="pva-check-", ignore_cleanup_errors=True) as folder:
        probe = Path(folder) / "check.html"
        probe.write_text(script, encoding="utf-8")
        args = [browser, "--headless", "--disable-gpu", "--disable-extensions", "--disable-background-networking",
                "--no-first-run", "--no-default-browser-check", "--disable-sync",
                "--host-resolver-rules=MAP * ~NOTFOUND", "--user-data-dir=" + str(probe.parent / "profile"),
                "--virtual-time-budget=4000", "--dump-dom", probe.as_uri()]
        try:
            proc = subprocess.run(args, capture_output=True, timeout=25, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VerificationUnavailable("검증용 Chromium을 시작하거나 실행 결과를 읽을 수 없습니다.") from exc
    match = re.search(rb'<pre id="receipt">([A-Za-z0-9+/=]+)</pre>', proc.stdout)
    if not match:
        raise VerificationUnavailable("검증 브라우저가 실행 기록을 반환하지 않았습니다. Chromium의 헤드리스 실행 환경을 확인하세요.")
    return _evaluate_rows(json.loads(base64.b64decode(match[1]).decode()), checks, spec)


def _evaluate_rows(rows, checks, spec):
    if len(rows) != len(checks) or not rows:
        raise ValueError("The browser could not run every requested action.")
    evidence = []
    changed = set()
    for row, check in zip(rows, checks):
        if "error" in row:
            raise ValueError(row["error"])
        if not _matches(row["after"], check["contains"]):
            raise ValueError(f"Action {check['action']} with {check['inputs']} should set {check['output']} "
                             f"to include {check['contains']!r}. Observed {row['after'][:180]!r}.")
        if row["before"] != row["after"]:
            changed.add(check["action"])
        evidence.append({"action": spec["actions"][check["action"]]["label"], "inputs": check["inputs"],
                         "setup": check.get("setup", []),
                         "expected": check["contains"], "observed": row["after"][:300]})
    unproven = set(range(len(spec["actions"]))) - changed
    if unproven:
        raise ValueError(f"Actions {sorted(unproven)} need a non-default case that changes a visible field. "
                         "Use setup steps if the action needs existing state.")
    return {"passed": True, "cases": evidence}
