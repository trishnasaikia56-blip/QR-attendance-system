document.addEventListener("submit", (event) => {
  const message = event.target.dataset.confirm;
  if (message && !window.confirm(message)) event.preventDefault();
});

document.querySelectorAll("[data-show-password]").forEach((box) => {
  const input = document.getElementById(box.dataset.showPassword);
  box.addEventListener("change", () => {
    input.type = box.checked ? "text" : "password";
  });
});

document.querySelector("[data-print]")?.addEventListener("click", () => window.print());

function openLinkedDetails() {
  const target = document.getElementById(location.hash.slice(1));
  if (target instanceof HTMLDetailsElement) target.open = true;
}

window.addEventListener("hashchange", openLinkedDetails);
openLinkedDetails();

const roll = document.getElementById("roll-input");
document.querySelectorAll("[data-edit-roll]").forEach((button) => {
  button.addEventListener("click", () => {
    roll.value = button.dataset.editRoll;
    roll.focus();
  });
});

window.addEventListener("pageshow", () => {
  const password = document.querySelector("[data-show-password]");
  if (password) {
    password.checked = false;
    document.getElementById(password.dataset.showPassword).type = "password";
  }
});
