let i = 0;
while (true) { const t = Date.now(); while (Date.now() - t < 50) {} i += 1; }
