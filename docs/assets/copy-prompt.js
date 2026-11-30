// The plain-text link also works without JavaScript or clipboard access.
async function enablePromptCopy() {
  const link = document.getElementById("ai-prompt");
  if (!navigator.clipboard?.writeText) return;

  const response = await fetch(link.href);
  if (!response.ok) return;
  const prompt = await response.text();

  const button = document.createElement("button");
  button.type = "button";
  button.className = link.className;
  button.textContent = "Copy prompt for AI";
  const status = document.getElementById("copy-status");
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(prompt);
      status.textContent = "Copied.";
    } catch {
      button.replaceWith(link);
      status.textContent = "Clipboard unavailable. Open the prompt to copy it.";
      link.focus();
    }
  });
  link.replaceWith(button);
}

enablePromptCopy().catch(() => {
  // Keep the original link if the prompt could not be loaded.
});
