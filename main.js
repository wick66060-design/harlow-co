(() => {
  'use strict';

  history.scrollRestoration = 'manual';
  window.scrollTo(0, 0);

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const clamp = (value, min = 0, max = 1) => Math.min(max, Math.max(min, value));
  const easeOutCubic = value => 1 - Math.pow(1 - clamp(value), 3);
  const smoothstep = value => { const t = clamp(value); return t * t * (3 - 2 * t); };

  const canvas = $('#hero-canvas');
  const ctx = canvas.getContext('2d', { alpha: true, desynchronized: true });
  const poster = $('.hero__poster');
  const nav = $('#nav');
  const wordmark = $('.nav__wordmark');
  const menu = $('#menu');
  const burger = $('#burger');
  const payoff = $('#payoff');
  const shade = $('#hero-shade');
  const cue = $('#cue');
  const sheet = $('#sheet');
  const lenisAvailable = typeof window.Lenis === 'function';
  const isMobile = () => window.innerWidth <= 767;

  let viewWidth = window.innerWidth;
  let viewHeight = window.innerHeight;
  let walkDistance = 1.2 * viewHeight;
  let holdDistance = .35 * viewHeight;
  let printDistance = .75 * viewHeight;
  let latestScroll = 0;
  let lastProgress = -1;
  let lenis = null;

  const resizeCanvas = () => {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(window.innerWidth * dpr);
    canvas.height = Math.round(window.innerHeight * dpr);
    canvas.style.width = `${window.innerWidth}px`;
    canvas.style.height = `${window.innerHeight}px`;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    viewWidth = window.innerWidth;
    viewHeight = window.innerHeight;
    walkDistance = 1.2 * viewHeight;
    holdDistance = .35 * viewHeight;
    printDistance = .75 * viewHeight;
    lastProgress = -1;
    drawSalonScene(clamp(latestScroll / walkDistance));
  };

  const drawSalonScene = progress => {
    if (!poster.complete || !poster.naturalWidth) return;
    const width = window.innerWidth;
    const height = window.innerHeight;
    const scale = Math.max(width / poster.naturalWidth, height / poster.naturalHeight) * (1 + .24 * clamp(progress));
    const dw = poster.naturalWidth * scale;
    const dh = poster.naturalHeight * scale;
    const anchor = isMobile() ? .5 - .12 * clamp(progress) : .5;
    const dx = (width - dw) * anchor;
    const dy = (height - dh) * .5;
    ctx.clearRect(0, 0, width, height);
    ctx.drawImage(poster, dx, dy, dw, dh);
    canvas.classList.add('is-ready');
    lastProgress = progress;
  };

  const chairLayer = $('#hero-idle');

  const activateChair = active => {
    shade.classList.toggle('is-active', active);
    payoff.classList.toggle('is-visible', active);
  };

  const updatePrices = scrollY => {
    const prices = $('#prices');
    const pricesTop = prices.getBoundingClientRect().top + scrollY;
    $$('.calc').forEach((calc, index) => {
      let print;
      if (isMobile()) {
        const columnTop = calc.getBoundingClientRect().top;
        print = clamp((.92 * viewHeight - columnTop) / (.55 * viewHeight));
      } else {
        const offset = [0, .04, .12][index];
        print = clamp(((scrollY - pricesTop) / printDistance - offset) / .88);
      }
      const receipt = $('.receipt', calc);
      $('.receipt__tier', calc).textContent = calc.dataset.tier;
      receipt.style.clipPath = `inset(0 0 ${(1 - print) * 100}% 0)`;
      receipt.style.transform = `translateY(${-8 * (1 - print)}px)`;
      let total = 0;
      $$('.receipt__lines .receipt__row', calc).forEach((row, rowIndex) => {
        if (print >= (rowIndex + 1) / 7) total += Number(row.dataset.price || 0);
      });
      if (print >= 6 / 7) total = Number(calc.dataset.total);
      $('.calc__display', calc).textContent = `$${total.toFixed(2)}`;
    });
  };

  const updateServices = () => {
    $$('.service-card').forEach((card, index) => {
      const rect = card.getBoundingClientRect();
      const stagger = isMobile() ? (index % 2) * .08 : index * .07;
      const q = easeOutCubic(clamp((viewHeight - rect.top) / (.6 * viewHeight) - stagger));
      card.style.opacity = String(q);
      card.style.transform = `translateY(${(1 - q) * 160}px)`;
      const frame = $('.service-card__frame', card);
      const k = clamp((viewHeight - rect.top) / (viewHeight + rect.height));
      const offset = (.5 - k) * .1 * rect.height;
      $('.service-card__portrait', card).style.transform = `translateY(${offset}px) scale(1.08)`;
    });
  };

  const render = scrollY => {
    latestScroll = scrollY;
    const progress = clamp(scrollY / walkDistance);
    const chair = progress >= .995 && scrollY < walkDistance + holdDistance + viewHeight;
    // Street → chair crossfade, scrubbed by scroll over the last 18% of the walk
    // (smoothstep so it eases in and out and reverses cleanly when scrolling back).
    const mix = smoothstep((progress - .82) / .18);
    chairLayer.style.opacity = String(mix);
    chairLayer.classList.toggle('is-active', mix > .02);
    wordmark.style.opacity = String(clamp((progress - .14) / .1));
    nav.classList.toggle('is-light', sheet.getBoundingClientRect().top <= 40);
    cue.style.opacity = progress >= .06 ? '0' : String(1 - progress / .06);
    cue.style.visibility = progress >= .06 ? 'hidden' : 'visible';
    activateChair(chair);
    if (Math.abs(progress - lastProgress) > .0001) drawSalonScene(progress);
    updateServices();
    updatePrices(scrollY);
  };

  const setMenu = open => {
    burger.classList.toggle('is-open', open);
    burger.setAttribute('aria-expanded', String(open));
    burger.setAttribute('aria-label', open ? 'Close menu' : 'Open menu');
    menu.classList.toggle('is-open', open);
    menu.setAttribute('aria-hidden', String(!open));
    document.body.classList.toggle('menu-open', open);
    if (lenis) open ? lenis.stop() : lenis.start();
  };
  burger.addEventListener('click', () => setMenu(!burger.classList.contains('is-open')));

  const getScrollTarget = key => {
    if (key === 'top') return 0;
    if (key === 'prices') {
      const top = $('#prices').getBoundingClientRect().top + window.scrollY;
      return top + (isMobile() ? 0 : printDistance);
    }
    if (key === 'story') return sheet.getBoundingClientRect().top + window.scrollY;
    const target = document.getElementById(key);
    return target ? target.getBoundingClientRect().top + window.scrollY : 0;
  };

  const scrollTo = key => {
    const target = getScrollTarget(key);
    setMenu(false);
    if (lenis) {
      lenis.scrollTo(target, { duration: 2.2, easing: t => 1 - Math.pow(1 - t, 4) });
    } else {
      const start = window.scrollY;
      const delta = target - start;
      const startTime = performance.now();
      const tick = now => {
        const t = clamp((now - startTime) / 2200);
        window.scrollTo(0, start + delta * (1 - Math.pow(1 - t, 4)));
        if (t < 1) requestAnimationFrame(tick);
      };
      requestAnimationFrame(tick);
    }
  };

  $$('[data-scroll]').forEach(element => {
    element.addEventListener('click', event => {
      event.preventDefault();
      scrollTo(element.dataset.scroll);
    });
  });

  const revealObserver = new IntersectionObserver(entries => {
    entries.forEach(entry => {
      if (entry.isIntersecting) {
        entry.target.classList.add('is-revealed');
        revealObserver.unobserve(entry.target);
      }
    });
  }, { threshold: .2 });
  $$('.reveal').forEach(element => revealObserver.observe(element));

  let rafId = 0;
  const tick = time => {
    if (lenis) lenis.raf(time);
    render(lenis ? lenis.animatedScroll : window.scrollY);
    rafId = requestAnimationFrame(tick);
  };
  if (lenisAvailable) lenis = new Lenis({ lerp: .1, wheelMultiplier: 1, smoothWheel: true, syncTouch: false });
  window.addEventListener('scroll', () => { if (!lenis) render(window.scrollY); }, { passive: true });
  window.addEventListener('resize', () => {
    const widthChanged = window.innerWidth !== viewWidth;
    const heightChanged = Math.abs(window.innerHeight - viewHeight) > 120;
    if (widthChanged || heightChanged) {
      resizeCanvas();
      render(lenis ? lenis.animatedScroll : window.scrollY);
    }
  }, { passive: true });
  window.addEventListener('keydown', event => {
    if (event.key === 'Escape' && burger.classList.contains('is-open')) setMenu(false);
  });

  resizeCanvas();
  poster.addEventListener('load', () => drawSalonScene(clamp(latestScroll / walkDistance)), { once: true });
  if (document.fonts?.ready) document.fonts.ready.then(() => {
    resizeCanvas();
    render(window.scrollY);
  });
  rafId = requestAnimationFrame(tick);
})();
