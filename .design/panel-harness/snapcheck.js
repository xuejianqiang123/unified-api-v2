// 快照语义证据提取（供 qa-cdp.js eval exprFile 用）
(() => {
  const $ = (s) => document.querySelector(s);
  const rows = [...document.querySelectorAll("tr.pool-row[data-row]")].map((tr) => {
    const st = tr.querySelector(".st");
    return {
      row: tr.getAttribute("data-row"),
      statusClass: st ? st.className : null,
      statusWord: st ? st.textContent.trim() : null,
      text: tr.innerText.replace(/\n+/g, " | "),
    };
  });
  const ts = $("#meta-ts");
  const banner = $("#banner");
  return {
    bannerHidden: banner ? banner.classList.contains("hidden") : null,
    bannerText: $("#banner-text") ? $("#banner-text").textContent : null,
    retryVisible: $("#btn-retry") ? !$("#btn-retry").closest(".hidden") : null,
    tsText: ts ? ts.textContent : null,
    tsDim: ts ? ts.classList.contains("is-dim") : null,
    tsColor: ts ? getComputedStyle(ts).color : null,
    kpiBad: $("#kpi-bad") ? $("#kpi-bad").textContent : null,
    kpiBadDanger: $("#kpi-bad") ? $("#kpi-bad").classList.contains("is-danger") : null,
    kpiPools: $("#kpi-pools") ? $("#kpi-pools").textContent : null,
    kpiAccounts: $("#kpi-accounts") ? $("#kpi-accounts").textContent : null,
    rows,
  };
})()
