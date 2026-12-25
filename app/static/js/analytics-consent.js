(() => {
  "use strict";
  const script = document.currentScript;
  const id = script.dataset.measurementId;
  if (!/^G-[A-Z0-9]+$/.test(id)) return;
  const banner = document.getElementById("ae-cookie-banner");
  const manager = document.getElementById("ae-cookie-settings");
  const key = "ae_stats_choice_v1";
  let choice, active = false;
  try { const saved = JSON.parse(localStorage.getItem(key) || "null"); if (saved && Date.now() - saved.at < 180*864e5) choice = saved.value; } catch {}
  const cleanLocation = location.origin + location.pathname;
  let referrer = "";
  try { const url = new URL(document.referrer); referrer = url.origin; } catch {}
  const lead = ["school", "bus_rental", "contact"].includes(script.dataset.lead) ? script.dataset.lead : "";
  let leadSent = false;
  const send = (name, data = {}) => {
    if (active && choice === "granted") window.gtag("event", name, {...data, page_location: cleanLocation, page_referrer: referrer});
  };
  const attributionKey = "ae_lead_source_v1";
  let attribution = null;
  function captureAttribution(){
    try {
      const old = JSON.parse(sessionStorage.getItem(attributionKey) || "null");
      if(old && Date.now()-old.at < 1800000){ attribution=old; return; }
    } catch {}
    const q = new URLSearchParams(location.search);
    let host = "";
    try { host = new URL(document.referrer).hostname; } catch {}
    const medium = (q.get("utm_medium") || "").toLowerCase();
    let source = "Direct / Unknown";
    if (/^(cpc|ppc|paidsearch)$/.test(medium) || q.has("gclid")) source="Paid Search";
    else if (/social/.test(medium) || /(^|\.)(facebook\.com|instagram\.com|linkedin\.com|tiktok\.com)$/.test(host)) source="Social";
    else if(q.has("utm_source") || medium) source="Campaign";
    else if(/(^|\.)google\.[a-z.]+$/.test(host)) source="Google Organic";
    else if(host && host!==location.hostname) source="Referral";
    attribution={source,landing:location.pathname,device:matchMedia("(max-width: 767px)").matches?"Mobile":"Desktop / Tablet",at:Date.now()};
    try { sessionStorage.setItem(attributionKey,JSON.stringify(attribution)); } catch {}
  }
  document.addEventListener("submit",event=>{
    const form=event.target;
    if(choice!=="granted" || !attribution || !(form instanceof HTMLFormElement)) return;
    if(form.method.toLowerCase()!=="post" || new URL(form.action,location.href).origin!==location.origin) return;
    if(!form.querySelector('[name="privacy_consent"]')) return;
    for(const [name,value] of Object.entries({_ae_source:attribution.source,_ae_landing:attribution.landing,_ae_device:attribution.device})){
      let field=form.querySelector('input[name="'+name+'"]');
      if(!field){field=document.createElement("input");field.type="hidden";field.name=name;form.appendChild(field);}
      field.value=value;
    }
  },true);
  function start() {
    captureAttribution();
    if (active) return;
    active = true;
    window["ga-disable-" + id] = false;
    window.dataLayer = window.dataLayer || [];
    window.gtag = function(){ window.dataLayer.push(arguments); };
    window.gtag("consent", "default", {analytics_storage:"denied",ad_storage:"denied",ad_user_data:"denied",ad_personalization:"denied"});
    window.gtag("consent", "update", {analytics_storage:"granted"});
    window.gtag("js", new Date());
    window.gtag("config", id, {send_page_view:false,allow_google_signals:false,allow_ad_personalization_signals:false,page_location:cleanLocation,page_referrer:referrer,cookie_expires:15552000,cookie_update:false});
    send("page_view");
    if (lead && !leadSent) { send("generate_lead", {lead_type:lead}); leadSent = true; }
    const tag = document.createElement("script"); tag.async = true; tag.src = "https://www.googletagmanager.com/gtag/js?id=" + encodeURIComponent(id); document.head.appendChild(tag);
  }
  function clearCookies(){
    for (const pair of document.cookie.split(";")) {
      const name = pair.trim().split("=")[0];
      if (!/^_ga(?:_|$)/.test(name)) continue;
      for (const domain of ["", ";domain=" + location.hostname, ";domain=." + location.hostname]) document.cookie = name + "=;max-age=0;path=/" + domain;
    }
  }
  function pick(value){
    const wasActive = active;
    choice = value;
    try { localStorage.setItem(key, JSON.stringify({value,at:Date.now()})); } catch {}
    banner.hidden = true;
    if (value === "granted") { start(); manager.focus({preventScroll:true}); }
    else { attribution=null; try { sessionStorage.removeItem(attributionKey); } catch {} window["ga-disable-" + id] = true; clearCookies(); if (wasActive) location.reload(); else manager.focus({preventScroll:true}); }
  }
  banner.querySelectorAll("[data-consent]").forEach(b=>b.addEventListener("click",()=>pick(b.dataset.consent)));
  manager.addEventListener("click",()=>{ banner.hidden = false; banner.querySelector("button").focus(); });
  document.addEventListener("click", event => {
    const a=event.target.closest && event.target.closest("a[href]"); if (!a) return;
    const href=a.getAttribute("href") || "";
    if (/^tel:/i.test(href)) send("phone_click");
    else if (/^mailto:/i.test(href)) send("email_click");
    else { try { const u=new URL(href,location.href); if (["wa.me","api.whatsapp.com","web.whatsapp.com"].includes(u.hostname)) send("whatsapp_click"); else if (u.origin===location.origin && u.pathname==="/anfrage") send("inquiry_open"); else if (u.origin===location.origin && u.pathname==="/kontakt") send("contact_open"); } catch {} }
  }, true);
  if (choice === "granted") start(); else if (choice !== "denied") banner.hidden = false;
})();