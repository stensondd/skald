// When bard.py --browser opens its local collect page, send it every open tab's URL
// and close the page. Nothing is sent anywhere else.
const SERVER = "http://127.0.0.1:8765";  // must match COLLECT_PORT in browser_tabs.py

chrome.tabs.onUpdated.addListener(async (tabId, changeInfo, tab) => {
  if (changeInfo.status !== "complete" || !tab.url || !tab.url.startsWith(SERVER + "/skald-collect")) {
    return;
  }
  const tabs = await chrome.tabs.query({});
  const urls = tabs.map((t) => t.url || t.pendingUrl).filter(Boolean);
  try {
    await fetch(SERVER + "/tabs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ urls }),
    });
  } catch (e) {
    console.warn("Skald Tabs: bard.py isn't listening", e);
  }
  chrome.tabs.remove(tabId);
});
