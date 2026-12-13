"use strict";

function bindPhotoCrop(onConfirm, syncBackButton) {
  const dialog = document.getElementById("photo-crop");
  const frame = document.getElementById("photo-crop-frame");
  const image = document.getElementById("photo-crop-image");
  const zoom = document.getElementById("photo-crop-zoom");
  const confirm = document.getElementById("photo-crop-confirm");
  const status = document.getElementById("photo-crop-status");
  let photo;
  let drag;

  function showStatus(message) {
    status.textContent = message;
    status.hidden = !message;
  }

  function paint() {
    const {width, height} = photo;
    const side = Math.min(width, height) / Number(zoom.value);
    const left = Math.max(0, Math.min(photo.centerX - side / 2, width - side));
    const top = Math.max(0, Math.min(photo.centerY - side / 2, height - side));
    Object.assign(photo, {side, left, top, centerX: left + side / 2, centerY: top + side / 2});
    image.style.width = width / side * 100 + "%";
    image.style.height = height / side * 100 + "%";
    image.style.left = -left / side * 100 + "%";
    image.style.top = -top / side * 100 + "%";
  }

  function shift(dx, dy) {
    photo.centerX -= dx * photo.side / frame.clientWidth;
    photo.centerY -= dy * photo.side / frame.clientHeight;
    paint();
  }

  frame.addEventListener("pointerdown", event => {
    if (!photo?.side || !event.isPrimary || event.button !== 0) return;
    frame.setPointerCapture(event.pointerId);
    drag = {id: event.pointerId, x: event.clientX, y: event.clientY};
  });
  frame.addEventListener("pointermove", event => {
    if (drag?.id !== event.pointerId) return;
    shift(event.clientX - drag.x, event.clientY - drag.y);
    drag.x = event.clientX;
    drag.y = event.clientY;
  });
  frame.addEventListener("lostpointercapture", () => { drag = undefined; });
  frame.addEventListener("keydown", event => {
    const offsets = {ArrowLeft: [-12, 0], ArrowRight: [12, 0], ArrowUp: [0, -12], ArrowDown: [0, 12]};
    if (!photo?.side || !Object.hasOwn(offsets, event.key)) return;
    event.preventDefault();
    shift(...offsets[event.key]);
  });
  zoom.addEventListener("input", paint);
  document.getElementById("photo-crop-cancel").onclick = () => dialog.close();
  dialog.addEventListener("close", () => {
    if (photo) URL.revokeObjectURL(photo.url);
    photo = undefined;
    drag = undefined;
    image.hidden = true;
    image.removeAttribute("src");
    frame.removeAttribute("aria-busy");
    syncBackButton();
  });

  confirm.onclick = () => {
    const selected = photo;
    if (!selected?.side) return;
    const {left, top, side, name} = selected;
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = Math.min(1080, Math.max(64, Math.round(side)));
    const ctx = canvas.getContext("2d", {alpha: false});
    if (!ctx) {
      showStatus("Не удалось подготовить фото.");
      return;
    }
    ctx.fillStyle = "#1c1e2e";
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(image, left, top, side, side, 0, 0, canvas.width, canvas.height);
    confirm.disabled = true;
    canvas.toBlob(blob => {
      if (photo !== selected || !dialog.open) return;
      if (!blob) {
        confirm.disabled = false;
        showStatus("Не удалось сохранить кадр. Попробуй ещё раз.");
        return;
      }
      onConfirm(new File([blob], name.replace(/\.[^.]+$/, "") + ".jpg", {type: blob.type}));
      dialog.close();
    }, "image/jpeg", .92);
  };

  return async file => {
    const selected = {url: URL.createObjectURL(file), name: file.name};
    photo = selected;
    zoom.value = "1";
    zoom.disabled = confirm.disabled = true;
    showStatus("Открываем фото…");
    frame.setAttribute("aria-busy", "true");
    image.src = selected.url;
    dialog.showModal();
    syncBackButton();
    try { await image.decode(); }
    catch {
      if (photo === selected && dialog.open) {
        frame.removeAttribute("aria-busy");
        showStatus("Не удалось открыть фото. Выбери другой файл.");
      }
      return;
    }
    if (photo !== selected || !dialog.open) return;
    Object.assign(selected, {
      width: image.naturalWidth, height: image.naturalHeight,
      centerX: image.naturalWidth / 2, centerY: image.naturalHeight / 2,
    });
    paint();
    image.hidden = false;
    zoom.disabled = confirm.disabled = false;
    frame.removeAttribute("aria-busy");
    showStatus("");
    frame.focus();
  };
}
