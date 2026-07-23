const conditions = document.querySelector("#conditions");
const hiddenConditions = document.querySelector("#conditions-json");

function escapeHtml(value) {
  return String(value).replace(/[&<>'"]/g, char => ({"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;",'"':"&quot;"}[char]));
}

function addCondition(key = "", value = "") {
  if (!conditions) return;
  const row = document.createElement("div");
  row.className = "condition-row";
  row.innerHTML = `<input class="condition-key" placeholder="조건명 (예: 기준일)" value="${escapeHtml(key)}"><input class="condition-value" placeholder="값" value="${escapeHtml(value)}"><button type="button" title="삭제">×</button>`;
  row.querySelector("button").addEventListener("click", () => row.remove());
  conditions.appendChild(row);
}

document.querySelector("#add-condition")?.addEventListener("click", () => addCondition());
document.querySelector("#job-form")?.addEventListener("submit", () => {
  const items = [...document.querySelectorAll(".condition-row")].map(row => ({
    key: row.querySelector(".condition-key").value.trim(), value: row.querySelector(".condition-value").value.trim()
  })).filter(item => item.key);
  hiddenConditions.value = JSON.stringify(items);
});

const jobList = document.querySelector("#job-list");
const jobSearch = document.querySelector("#job-search");
const jobScrollArea = document.querySelector("#job-scroll-area");
const jobSentinel = document.querySelector("#job-scroll-sentinel");
let jobOffset = jobList?.querySelectorAll(".job-row").length || 0;
let jobQuery = "";
let jobsLoading = false;
let jobsHaveMore = jobSentinel?.dataset.hasMore === "true";
let searchTimer;

function jobRow(job) {
  const template = job.template_name ? ` · ${escapeHtml(job.template_name)}` : "";
  return `<a class="job-row" href="/jobs/${job.id}"><div><strong>${escapeHtml(job.request_number)}</strong><small>${escapeHtml(job.processor_name)}${template}</small></div><div class="job-meta"><span class="status status-${escapeHtml(job.status.toLowerCase())}">${escapeHtml(job.status)}</span><small>${escapeHtml(job.created_at.slice(0, 10))}</small></div></a>`;
}

async function loadJobs({ reset = false } = {}) {
  if (!jobList || jobsLoading || (!reset && !jobsHaveMore)) return;
  jobsLoading = true;
  jobSentinel?.classList.add("visible");
  const offset = reset ? 0 : jobOffset;
  try {
    const response = await fetch(`/api/jobs?offset=${offset}&limit=10&q=${encodeURIComponent(jobQuery)}`);
    if (!response.ok) throw new Error("작업 목록을 불러오지 못했습니다.");
    const payload = await response.json();
    if (reset) jobList.innerHTML = "";
    jobList.insertAdjacentHTML("beforeend", payload.items.map(jobRow).join(""));
    jobOffset = offset + payload.items.length;
    jobsHaveMore = payload.has_more;
    if (reset && payload.items.length === 0) {
      jobList.innerHTML = `<div class="empty">${jobQuery ? "일치 가능성이 있는 작업이 없습니다." : "아직 생성한 보고서가 없습니다."}</div>`;
    }
  } catch (error) {
    if (reset) jobList.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
  } finally {
    jobsLoading = false;
    jobSentinel?.classList.remove("visible");
  }
}

jobSearch?.addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    jobQuery = jobSearch.value.trim();
    jobOffset = 0;
    jobsHaveMore = true;
    if (jobScrollArea) jobScrollArea.scrollTop = 0;
    loadJobs({ reset: true });
  }, 250);
});

jobScrollArea?.addEventListener("scroll", () => {
  const remaining = jobScrollArea.scrollHeight - jobScrollArea.scrollTop - jobScrollArea.clientHeight;
  if (remaining < 80) loadJobs();
});

window.watchJob = function watchJob(jobId) {
  const timer = setInterval(async () => {
    try {
      const response = await fetch(`/api/jobs/${jobId}`);
      const job = await response.json();
      const badge = document.querySelector("#job-status");
      badge.textContent = job.status;
      badge.className = `status status-${job.status.toLowerCase()} large`;
      if (["COMPLETED", "FAILED"].includes(job.status)) { clearInterval(timer); window.location.reload(); }
    } catch (_) { /* retry */ }
  }, 2000);
};
