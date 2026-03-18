(function () {
  const frame = document.getElementById('workspace-frame');
  const tabs = Array.from(document.querySelectorAll('.workspace-tab'));
  const key = 'vm-agent-shell-tab';
  const sources = {
    copilot: '/copilot',
    deep: '/deep',
  };

  function activate(tab) {
    tabs.forEach((btn) => btn.classList.toggle('is-active', btn.dataset.tab === tab));
    frame.src = sources[tab] || sources.copilot;
    localStorage.setItem(key, tab);
  }

  tabs.forEach((btn) => {
    btn.addEventListener('click', () => activate(btn.dataset.tab));
  });

  activate(localStorage.getItem(key) || 'copilot');
})();
