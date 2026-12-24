import requests, json, time

BASE = 'http://localhost:8000/api/v1'

# 1. 登录
r = requests.post(f'{BASE}/auth/login', json={'username': 'operator01', 'password': 'Operator@123456'})
operator_token = r.json()['access_token']
operator_headers = {'Authorization': f'Bearer {operator_token}'}

r = requests.post(f'{BASE}/auth/login', json={'username': 'examiner01', 'password': 'Examiner@123456'})
examiner_token = r.json()['access_token']
examiner_headers = {'Authorization': f'Bearer {examiner_token}', 'Content-Type': 'application/json'}
print('✅ 登录成功（运行人员+考官）')

# 2. 提交考核卷
print('\n=== 提交考核卷 ===')
with open('/Users/ligang/Desktop/NukeAgent/tests/fixtures/test_exam_answer.docx', 'rb') as f:
    r = requests.post(f'{BASE}/safety_exam/submit',
        headers=operator_headers,
        data={'safety_exam_id': 'aaaaaaaa-0000-0000-0000-000000000001'},
        files={'file': ('test_exam_answer.docx', f,
                        'application/vnd.openxmlformats-officedocument.wordprocessingml.document')})
print(f'状态码: {r.status_code}')
if r.status_code != 202:
    print(f'错误: {r.text}')
    exit(1)
submission_id = r.json()['submission_id']
print(f'submission_id: {submission_id}')

# 3. 轮询，最多等4分钟
print('\n等待 AI 批改完成（最多4分钟）...')
for i in range(48):
    time.sleep(5)
    r = requests.get(f'{BASE}/safety_exam/pending-reviews', headers=examiner_headers)
    if r.status_code == 200:
        items = r.json().get('items', [])
        sub = next((x for x in items if x['submission_id'] == submission_id), None)
        if sub:
            print(f'\n  [{(i+1)*5}s] ✅ 进入待确认列表！')
            pr = sub['pre_review']
            print(f'  AI预批改得分: {pr["total_score"]}/{pr["full_score"]}')
            print(f'  需复核题数: {pr["needs_review_count"]}')
            if sub.get('weak_points'):
                wp_tags = [wp.get('tag', '?') for wp in sub['weak_points'][:3]]
                print(f'  前3个薄弱点: {wp_tags}')
            break
    if (i+1) % 6 == 0:
        print(f'  [{(i+1)*5}s] 仍在处理中...')
else:
    print('❌ 超时，处理未完成')
    exit(1)

# 4. 考官获取详情
print('\n=== 获取预批改详情 ===')
r = requests.get(f'{BASE}/safety_exam/submissions/{submission_id}/review', headers=examiner_headers)
print(f'状态码: {r.status_code}')
if r.status_code == 200:
    d = r.json()
    s = d['pre_review_summary']
    print(f'总分: {s["total_score"]}/{s["full_score"]} ({s["score_rate"]*100:.1f}%)')
    for q in s.get('by_question', [])[:4]:
        print(f'  Q{q["question_no"]} ({q["question_type"]}): {q.get("score",0)}/{q.get("full_score",0)}分, 需复核={q.get("needs_review",False)}')
    print(f'薄弱点数: {len(d.get("weak_points", []))}')
    if d.get('weak_points_summary'):
        print(f'薄弱点摘要: {d["weak_points_summary"][:150]}')

# 5. 考官确认
print('\n=== 考官确认发布 ===')
r = requests.post(f'{BASE}/safety_exam/submissions/{submission_id}/confirm',
    headers=examiner_headers,
    json={'action': 'approve', 'modifications': []})
print(f'状态码: {r.status_code}')
if r.status_code == 200:
    result = r.json()
    print(f'✅ 发布成功！')
    print(f'最终得分: {result["final_score"]}/{result["full_score"]} ({result["score_rate"]*100:.1f}%)')
    print(f'薄弱点数: {len(result["weak_points"])}')
    if result.get("weak_points_summary"):
        print(f'摘要: {result["weak_points_summary"][:200]}')
else:
    print(f'错误: {r.text[:200]}')
