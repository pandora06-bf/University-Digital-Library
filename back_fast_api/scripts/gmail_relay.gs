/**
 * Gmail relay cho LibManager (Google Apps Script).
 *
 * Render gói Free chặn cổng SMTP, nên API gửi email bằng cách POST JSON qua HTTPS tới
 * Web App này; script gửi thư bằng Gmail của tài khoản đã Deploy (khoảng 100 thư/ngày).
 *
 * Cài đặt (xem docs/Live_URL_Links.md):
 *   1. script.google.com → New project → dán file này → Save.
 *   2. Project Settings → Script Properties → thêm RELAY_SECRET = chuỗi ngẫu nhiên dài.
 *   3. Deploy → New deployment → Web app; Execute as: Me; Who has access: Anyone.
 *   4. Render: MAIL_RELAY_URL = URL .../exec, MAIL_RELAY_SECRET = cùng chuỗi ở bước 2.
 * Sửa code xong phải Deploy → Manage deployments → Edit → Version: New version (URL giữ nguyên).
 */
function doPost(e) {
  try {
    var expected = PropertiesService.getScriptProperties().getProperty('RELAY_SECRET');
    var body = JSON.parse((e && e.postData && e.postData.contents) || '{}');
    if (!expected || expected.length < 16 || body.secret !== expected) {
      return reply_({ ok: false, error: 'unauthorized' });
    }
    var to = String(body.to || '').trim();
    if (!/^[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+$/.test(to)) {
      return reply_({ ok: false, error: 'invalid recipient' });
    }
    if (MailApp.getRemainingDailyQuota() < 1) {
      return reply_({ ok: false, error: 'daily quota exceeded' });
    }
    MailApp.sendEmail({
      to: to,
      subject: String(body.subject || '').slice(0, 250),
      htmlBody: String(body.html || ''),
      name: String(body.name || 'Thư viện').slice(0, 100)
    });
    return reply_({ ok: true, remaining: MailApp.getRemainingDailyQuota() });
  } catch (err) {
    return reply_({ ok: false, retry: true, error: String(err).slice(0, 300) });
  }
}

function reply_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
