// 생성된 워크플로의 Code 노드를 꺼내 가짜 입력으로 실행해 본다
const fs = require('fs');
const dir = process.argv[2];
const load = f => JSON.parse(fs.readFileSync(`${dir}/${f}`, 'utf8'));
const codeOf = (wf, name) => wf.nodes.find(n => n.name === name).parameters.jsCode;
const run = (code, $json, nodes = {}) => new Function('$json', '$', '$execution', 'Buffer', code)($json, n => ({ item: { json: nodes[n] }, isExecuted: n in nodes }), { id: 'x1' }, Buffer);
const assert = (c, m) => { if (!c) { console.error('FAIL', m); process.exitCode = 1; } else console.log('ok  ', m); };
const b64 = s => Buffer.from(s).toString('base64');

const act = load('wf-03-actions.json');
const req = { op: 'rollback', deploy: 'demo-app', namespace: 'demo', user_id: 'U1', message_ts: '1000', manifest: 'demo/demo-app/deployment.yaml', max_replicas: 4 };
const cur = { statusCode: 200, body: { content: b64('image: x@sha256:aaaaaaaaaaaa1\nreplicas: 2\n'), sha: 's' } };
const prev = { statusCode: 200, body: { content: b64('image: x@sha256:bbbbbbbbbbbb1\nreplicas: 2\n') } };
const edit = codeOf(act, '파일 고치기');
let pick = run(codeOf(act, '직전 커밋'), { body: [{ sha: 'abcdef123', commit: { message: 'demo: 새 이미지', committer: { date: new Date(900e3).toISOString() } } }, { sha: 'p1' }] }, { '대상 판단': req });
assert(pick[0].json.last_at && pick[0].json.prev_sha === 'p1', '직전 커밋: 시각과 이전 sha');
let out = run(edit, prev, { '대상 판단': req, '현재 파일': cur, '직전 커밋': pick[0].json });
assert(out[0].json.ok === true, '보고서보다 앞선 커밋은 롤백한다');
pick = run(codeOf(act, '직전 커밋'), { body: [{ sha: 'abcdef123', commit: { message: 'demo: replicas 2 → 3', committer: { date: new Date(1100e3).toISOString() } } }, { sha: 'p1' }] }, { '대상 판단': req });
out = run(edit, prev, { '대상 판단': req, '현재 파일': cur, '직전 커밋': pick[0].json });
assert(out[0].json.ok === false && /보고서가 올라온 뒤/.test(out[0].json.note), '보고서 뒤에 바뀐 파일은 롤백하지 않는다');
out = run(edit, cur, { '대상 판단': { ...req, op: 'scale' }, '현재 파일': cur });
assert(out[0].json.ok === true && /replicas 2 → 3/.test(out[0].json.what), '증설은 그대로 동작');

out = run(edit, cur, { '대상 판단': { ...req, op: 'scale', max_replicas: 2 }, '현재 파일': cur });
assert(out[0].json.ok === false && /최대 2/.test(out[0].json.note), '증설 상한은 Deployment 가 선언한 값을 따른다');

// 대상은 코드에 적혀 있지 않다: 요청 정리는 형식만 보고, 허용 여부는 Deployment 의 어노테이션으로 정한다
const areq = codeOf(act, '요청 정리');
const click = (id, value, role = 'operator') => run(areq, { role, action: { id, value }, message_ts: String(Date.now() / 1000) })[0].json;
assert(click('act_restart', 'shop/cart-api').op === 'restart' && click('act_restart', 'shop/cart-api').namespace === 'shop', '다른 네임스페이스·이름도 요청으로 받는다');
assert(click('act_restart', 'shop/../x').op === 'deny' && click('act_restart', 'Shop/x').op === 'deny' && click('act_restart', 'x').op === 'deny', '형식이 틀린 대상은 거절');
assert(click('sec_delete_pod', 'shop/cart-api-1').op === 'delete_pod' && click('sec_delete_pod', 'shop/a b').op === 'deny', '격리 파드 삭제도 형식만 본다');
assert(click('act_restart', 'demo/demo-app', 'viewer').op === 'deny', 'operator 가 아니면 거절');
const tgt = codeOf(act, '대상 판단');
const dep = ann => ({ statusCode: 200, body: { metadata: { annotations: ann } } });
const judge = (op, res) => run(tgt, res, { '요청 정리': { op, namespace: 'shop', deploy: 'cart-api', user_id: 'U1' } })[0].json;
assert(judge('restart', dep({ 'kube-chatops.io/actions': 'restart, scale' })).ok === true, '허용을 선언한 Deployment 는 재시작한다');
assert(judge('restart', dep({})).ok === false && judge('restart', dep(undefined)).ok === false, '선언이 없는 Deployment 는 거절');
assert(judge('rollback', dep({ 'kube-chatops.io/actions': 'restart,scale', 'kube-chatops.io/manifest': 'a/b.yaml' })).ok === false, '선언에 없는 조치는 거절');
assert(/RoleBinding/.test(judge('restart', { statusCode: 403 }).note) && judge('restart', { statusCode: 404 }).ok === false, '권한 없는 네임스페이스·없는 Deployment 는 거절');
let j = judge('scale', dep({ 'kube-chatops.io/actions': 'scale', 'kube-chatops.io/manifest': 'shop/cart-api/deployment.yaml', 'kube-chatops.io/max-replicas': '10' }));
assert(j.ok === true && j.manifest === 'shop/cart-api/deployment.yaml' && j.max_replicas === 10, '증설은 선언된 파일 경로와 상한을 쓴다');
assert(judge('scale', dep({ 'kube-chatops.io/actions': 'scale' })).ok === false, '파일 경로가 없으면 증설 거절');
for (const bad of ['../other/deployment.yaml', 'a/../../b.yaml', '/etc/x.yaml', 'a/b.yaml?ref=x', 'a/b.json', 'a b.yaml'])
  assert(judge('scale', dep({ 'kube-chatops.io/actions': 'scale', 'kube-chatops.io/manifest': bad })).ok === false, `이상한 파일 경로는 거절: ${bad}`);
assert(JSON.stringify(act).includes('demo-app') === false, 'WF-03 에 앱 이름이 박혀 있지 않다');

const inv = load('wf-02-investigate.json');
const prep = codeOf(inv, '알림 정리');
const alertOf = pod => ({ body: { status: 'firing', alerts: [{ status: 'firing', startsAt: '2026-11-28T00:00:00Z', labels: { alertname: 'DemoCompromiseBlocked', namespace: 'demo', pod, auto_action: 'quarantine' }, annotations: { summary: 's' } }] } });
assert(run(prep, alertOf('demo-app-abc-1'))[0].json.quarantine?.pod === 'demo-app-abc-1', '정상 파드 이름은 격리 대상');
assert(run(prep, alertOf('../../deployments/x'))[0].json.quarantine === null, '형식이 틀린 파드 이름은 격리하지 않는다');

const aud = load('wf-99-audit.json');
const err = run(codeOf(aud, '오류 정리'), { workflow: { name: 'WF-02 <!channel>' }, execution: { id: 77, lastNodeExecuted: '보고', error: { message: 'boom `x` <@U1>' } } });
const note = run(codeOf(aud, '오류 알림 글'), err[0].json);
assert(/WF-02/.test(note[0].json.text) && !/<!channel>|<@U1>/.test(note[0].json.text) && /실행 77/.test(note[0].json.text), '오류 알림 글: 서식 문자 제거');
assert(aud.connections['오류 정리'].main[0].length === 2, '오류 정리 → 감사 + 알림');

// 알림 글: Slack 표기 제거
const dirty = alertOf('demo-app-abc-1'); dirty.body.alerts[0].annotations.summary = '공격 <!channel> <@U1> <http://evil|여기>';
assert(!/<!channel>|<@U1>|<http/.test(run(prep, dirty)[0].json.title), '알림 글에서 Slack 표기 제거');

// 격리 상한
const plan = codeOf(inv, '격리 계획');
const q = { quarantine: { namespace: 'demo', pod: 'demo-app-abc-1', reason: 'DemoCompromiseBlocked' } };
const podRes = { statusCode: 200, body: { metadata: { labels: { 'app.kubernetes.io/name': 'demo-app' } }, spec: { nodeName: 'n1' } } };
const listOf = n => ({ statusCode: 200, body: { items: Array(n).fill({}) } });
assert(run(plan, listOf(1), { '알림 정리': q, '파드 조회': podRes })[0].json.do === true, '격리 1개: 격리한다');
const capped = run(plan, listOf(3), { '알림 정리': q, '파드 조회': podRes })[0].json;
assert(capped.do === false && /상한/.test(capped.note), '격리 3개: 상한으로 멈춘다');
assert(run(plan, { statusCode: 403 }, { '알림 정리': q, '파드 조회': podRes })[0].json.do === true, '목록 조회 실패: 상한 없이 격리한다');

// 보고서: 보안 알림 조사에는 승인 버튼이 없다
const rep = codeOf(inv, '보고서 만들기');
const body = { statusCode: 200, body: { report: { status: 'warning', headline: 'h', actions: [{ type: 'restart', target: 'demo/deployment/demo-app', reason: 'r', risk: 'low' }] }, usage: {}, injection_suspected: [] } };
const reqOf = category => ({ started_at: Date.now(), channel_id: 'C', thread_id: 'T', alert: { alerts: [{ labels: { alertname: 'A', ...(category ? { category } : {}) } }] } });
const hasButtons = out => JSON.stringify(out).includes('act_restart');
assert(hasButtons(run(rep, { ...body, req: reqOf(null), ts: '1' })), '일반 알림: 재시작 버튼이 붙는다');
assert(!hasButtons(run(rep, { ...body, req: reqOf('security'), ts: '1' })), '보안 알림: 버튼이 붙지 않는다');
const sus = JSON.parse(JSON.stringify(body)); sus.body.injection_suspected = ['loki__waf_blocks'];
assert(!hasButtons(run(rep, { ...sus, req: reqOf(null), ts: '1' })), '지시문 의심: 버튼이 붙지 않는다');
const repeat = { statusCode: 200, body: { answer: '5분 전에 같은 알림을 조사했습니다', stopped_by: 'repeat', usage: {}, incident: { incident_id: 7, report_no: null } } };
assert(!/한도 도달/.test(JSON.stringify(run(rep, { ...repeat, req: reqOf(null), ts: '1' }))), '반복 알림 답에는 "한도 도달" 이 붙지 않는다');

// 대기열: 결과 webhook 의 본문을 보고서 입력으로 바꾼다
const got = run(codeOf(inv, '결과 받음'), { body: { job_id: 5, status_code: 200, result: { answer: 'a', usage: {} }, context: { req: reqOf(null), ts: '9' }, attempts: 2 } })[0].json;
assert(got.ts === '9' && got.statusCode === 200 && got.req.channel_id === 'C' && got.attempts === 2, '결과 받음: context 를 풀어 보고서 입력으로');
const viaJob = run(rep, got)[0].json;
assert(viaJob.ts === '9' && viaJob.channel === 'C' && /a/.test(viaJob.text), '결과 받음 → 보고서: 맡겨 둔 Slack 글을 고친다');
const failed = run(codeOf(inv, '접수 실패'), { statusCode: 429, body: {} }, { '조사 요청': reqOf(null), '조사 중 표시': { body: { ts: '3' } } })[0].json;
assert(/예산/.test(run(rep, failed)[0].json.text) && failed.ts === '3', '접수 실패(429): 바로 예산 안내');
let threw = false; try { run(codeOf(inv, '결과 받음'), { body: { job_id: 6 } }); } catch { threw = true; }
assert(threw, '결과 받음: context 없는 본문은 거절');
assert(inv.connections['접수됨?'].main[0].length === 0 && inv.connections['접수됨?'].main[1][0].node === '접수 실패', '접수되면 여기서 끝나고, 실패만 보고로 간다');
const enq = inv.nodes.find(n => n.name === '조사 접수');
assert(enq.retryOnFail === true && enq.maxTries === 3 && /key:/.test(enq.parameters.jsonBody), '조사 접수: 연결 실패는 같은 key 로 다시 시도');

// 승인 버튼의 대상: 보고서가 쓴 네임스페이스/이름이 그대로 버튼 값이 된다 (허용 여부는 WF-03 이 누른 시점에 확인)
const btnValue = (target, r = reqOf(null)) => { const b = JSON.parse(JSON.stringify(body)); b.body.report.actions[0].target = target;
  return (JSON.stringify(run(rep, { ...b, req: r, ts: '1' })).match(/"action_id":"act_restart","value":"([^"]*)"/) ?? [])[1] ?? null; };
assert(btnValue('demo/deployment/demo-app') === 'demo/demo-app', '버튼 값: 네임스페이스/이름');
assert(btnValue('shop/deployment/cart-api') === 'shop/cart-api' && btnValue('shop/cart-api') === 'shop/cart-api', '다른 네임스페이스의 대상도 버튼이 붙는다');
const nsReq = reqOf(null); nsReq.alert.commonLabels = { namespace: 'shop' };
assert(btnValue('cart-api', nsReq) === 'shop/cart-api' && btnValue('cart-api') === null, '이름만 오면 알림의 네임스페이스를 쓰고, 없으면 버튼을 붙이지 않는다');
assert(btnValue('shop/cart api') === null && btnValue('a/b/c/d') === null, '형식이 틀린 대상에는 버튼을 붙이지 않는다');
const other = alertOf('cart-1'); other.body.alerts[0].labels.namespace = 'shop';
assert(run(prep, other)[0].json.quarantine?.namespace === 'shop', '격리 대상 네임스페이스는 알림을 따른다 (권한은 RoleBinding 이 정한다)');
other.body.alerts[0].labels.namespace = 'Bad/ns';
assert(run(prep, other)[0].json.quarantine === null, '네임스페이스 형식이 틀리면 격리하지 않는다');
