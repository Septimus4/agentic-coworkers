// New agent form: pre-select the sources that the chosen starting point suggests.
const templates = document.querySelectorAll("input[name=template]");
const pick = () => {
  const chosen = document.querySelector("input[name=template]:checked").dataset.sources.split(",");
  document.querySelectorAll("input[name=sources]").forEach((box) => {
    box.checked = chosen.includes(box.value);
  });
};
templates.forEach((radio) => radio.addEventListener("change", pick));
if (templates.length) pick();
