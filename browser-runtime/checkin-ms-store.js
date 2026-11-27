// 账号级签到 msToken 存储（gitignore 目录 data/checkin-msToken.json）。
// 成功抓包的 msToken 与账号 Cookie 里的短值不同源，且绑定会话；按账号单独存，
// 避免单个值串味到其它账号。文件不存在/格式错误时返回空串，回退页面 JS 注入。
const fs = require('fs');
const path = require('path');

const FILE = path.join(__dirname, '..', 'data', 'checkin-msToken.json');

function loadMsToken(account, file = FILE) {
  if (!account) return '';
  try {
    const doc = JSON.parse(fs.readFileSync(file, 'utf8'));
    const v = doc && doc[account];
    return typeof v === 'string' ? v.trim() : '';
  } catch (e) {
    return '';
  }
}

module.exports = { loadMsToken, FILE };
