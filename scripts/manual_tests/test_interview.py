import requests, json

BASE = 'http://localhost:8000/api/v1'

r = requests.post(f'{BASE}/auth/login',
    json={'username': 'operator01', 'password': 'Operator@123456'})
token = r.json()['access_token']
headers = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'}
print('✅ 登录成功')

# 1. 创建答辩会话
print('\n=== 开始答辩会话 ===')
r = requests.post(f'{BASE}/interview/sessions', headers=headers,
    json={'exam_scope': '压水堆操纵员（RO）'})
print(f'状态码: {r.status_code}')
if r.status_code != 201:
    print(f'错误: {r.text}')
    exit(1)
data = r.json()
session_id = data['session_id']
print(f'session_id: {session_id}')
print(f'考官开场白:\n{data["message"]}\n')

# 2. 第一轮回答（暖场阶段）
print('=== 第1轮对话 ===')
r = requests.post(f'{BASE}/interview/sessions/{session_id}/chat',
    headers=headers,
    json={'message': '你好，我叫王雪纯，是一名运行人员，主要做压水堆操纵员，有项目经验。'})
print(f'状态码: {r.status_code}')
if r.status_code != 200:
    print(f'错误: {r.text}')
    exit(1)
data = r.json()
print(f'阶段: {data["current_stage"]}, 轮次: {data["total_turns"]}')
print(f'考官:\n{data["reply"][:300]}\n')

# 3. 第二轮
print('=== 第2轮对话 ===')
r = requests.post(f'{BASE}/interview/sessions/{session_id}/chat',
    headers=headers,
    json={'message': '我主要使用反应堆保护系统、专设安全设施，也接触过运行规程做了一些规程知识问答。毕业于核工程专业。'})
print(f'状态码: {r.status_code}')
data = r.json()
print(f'阶段: {data["current_stage"]}, 轮次: {data["total_turns"]}')
print(f'考官:\n{data["reply"][:300]}\n')

# 4. 第三轮
print('=== 第3轮对话 ===')
r = requests.post(f'{BASE}/interview/sessions/{session_id}/chat',
    headers=headers,
    json={'message': '反应堆保护系统的触发条件？它和Hashtable有什么区别？'})
print(f'状态码: {r.status_code}')
data = r.json()
print(f'阶段: {data["current_stage"]}, 轮次: {data["total_turns"]}, 已结束: {data["is_finished"]}')
print(f'考官:\n{data["reply"][:400]}\n')

print('✅ 执照答辩 Agent 测试通过！')
print(f'(session_id={session_id} 可继续追加对话)')
