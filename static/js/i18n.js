window.SiteLedgerI18n = {
  dict: {
    hi: {
      "Estimator": "लागत कैलकुलेटर",
      "Tracker": "खर्च ट्रैकर",
      "DSR Guide": "DSR गाइड",
      "Scanner": "ब्लूप्रिंट स्कैनर",
      "Pricing": "प्राइसिंग"
    }
  },
  toggle() {
    const lang = localStorage.getItem("sl_lang") === "hi" ? "en" : "hi";
    localStorage.setItem("sl_lang", lang);
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const key = el.getAttribute("data-i18n");
      el.textContent = lang === "hi" && this.dict.hi[key] ? this.dict.hi[key] : key;
    });
  }
};
