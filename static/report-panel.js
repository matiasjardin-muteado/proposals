document.querySelectorAll("[data-copy], [data-native-share]").forEach(button => {
  const nativeShare = button.dataset.nativeShare;
  if (nativeShare && navigator.share) button.hidden = false;
  button.addEventListener("click", async () => {
    const field = document.getElementById(nativeShare || button.dataset.copy);
    if (!field) return;
    if (nativeShare) {
      try { await navigator.share({text: field.value}); } catch { /* The user can cancel sharing. */ }
      return;
    }
    const status = button.parentElement.querySelector(".copy-status");
    try {
      await navigator.clipboard.writeText(field.value);
      if (status) status.textContent = "Copiado";
    } catch {
      field.focus();
      field.select();
      if (status) status.textContent = "El texto quedó seleccionado para copiar.";
    }
  });
});
