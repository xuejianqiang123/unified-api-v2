// WorkBuddy 账号「删除」按钮回归测试（前端）。
//
// 背景：账号页 WorkBuddy 行只有「停用」，其它 provider 都有「删除」。
// 后端端点 /workbuddy/remove 已补齐（panel_workbuddy_remove_test.go 覆盖），
// 这里守前端三件事：
//  1. WorkBuddy 行必须渲染出「删除」按钮，且指向 removeWBAcc(uid)；
//  2. 删除函数必须打二次确认（破坏性操作，凭证含 refresh token）；
//  3. 删除函数必须调 /workbuddy/remove 并带 uid，成功后刷新账号列表。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');

test('WorkBuddy 行渲染「删除」按钮并绑定 removeWBAcc', () => {
  // 账号表渲染里 delBtn 的 provider 分支必须包含 workbuddy
  const m = html.match(/const delBtn=[\s\S]*?;\n/);
  assert.ok(m, '找不到账号表 delBtn 定义');
  assert.match(m[0], /workbuddy/, `delBtn 分支未包含 workbuddy：${m[0]}`);
  assert.match(m[0], /removeWBAcc\(/, 'delBtn 应调用 removeWBAcc');
});

test('removeWBAcc 有二次确认，且提示备份/恢复路径', () => {
  const m = html.match(/function removeWBAcc\([\s\S]*?\n\}/);
  assert.ok(m, '缺少 removeWBAcc 函数');
  assert.match(m[0], /confirm\(/, '删除必须二次确认');
  assert.match(m[0], /备份|重新导入|恢复/, '确认文案应说明凭证会备份或需重新导入');
});

test('removeWBAcc 调 /workbuddy/remove 并带 uid，成功后刷新', () => {
  const m = html.match(/function removeWBAcc\([\s\S]*?\n\}/);
  assert.ok(m, '缺少 removeWBAcc 函数');
  assert.match(m[0], /post\('\/workbuddy\/remove'/,
    `应调用 /workbuddy/remove：${m[0]}`);
  assert.match(m[0], /uid/, '请求体应带 uid 字段');
  assert.match(m[0], /loadAccounts\(\)/, '成功后应刷新账号列表');
});
