/* BizHub Market vendor-profile Add to Cart repair.
   Intercepts legacy inline handlers (including the broken escaped-quote version)
   and sends one authoritative request to the Flask session cart. */
(function () {
  'use strict';

  function getProductId(button) {
    var raw = button.getAttribute('onclick') || '';
    var match = raw.match(/addToCartWithQty\s*\(\s*\\?['"]?(\d+)/i);
    if (match) return match[1];
    var stepper = button.closest('.p-body')?.querySelector('.qty-stepper[data-product-id]');
    return stepper ? stepper.getAttribute('data-product-id') : null;
  }

  function getQuantity(button) {
    var body = button.closest('.p-body');
    var input = body && body.querySelector('.qty-input');
    var qty = input ? parseInt(input.value, 10) : 1;
    if (!Number.isFinite(qty)) qty = 1;
    return Math.max(1, Math.min(999, qty));
  }

  function getTitle(button) {
    var body = button.closest('.p-body');
    var title = body && body.querySelector('.p-title');
    return title ? title.textContent.trim() : 'Product';
  }

  function getPrice(button) {
    var body = button.closest('.p-body');
    var stepper = body && body.querySelector('.qty-stepper[data-price]');
    var value = button.getAttribute('data-price') || (stepper && stepper.getAttribute('data-price'));
    if (value !== null && value !== undefined && value !== '') return Number(value) || 0;
    var text = body ? body.textContent : '';
    var match = text.match(/GH\s*₵\s*([\d,]+(?:\.\d{1,2})?)/i);
    return match ? Number(match[1].replace(/,/g, '')) : 0;
  }

  function updateCartBadge(count) {
    var link = document.querySelector('.bh-sub a[href="/cart"], .bh-sub a[href*="cart"]');
    if (!link) return;
    var badge = link.querySelector('[data-bizhub-cart-count]');
    if (!badge) {
      badge = document.createElement('span');
      badge.setAttribute('data-bizhub-cart-count', '1');
      badge.style.cssText = 'background:#febd69;color:#000;padding:1px 6px;border-radius:999px;margin-left:4px;font-size:10px;font-weight:900';
      link.appendChild(badge);
    }
    badge.textContent = String(count);
    badge.hidden = false;
  }

  function notify(message, good) {
    var old = document.getElementById('bizhubCartFixNotice');
    if (old) old.remove();
    var node = document.createElement('div');
    node.id = 'bizhubCartFixNotice';
    node.textContent = message;
    node.style.cssText = 'position:fixed;z-index:100001;left:50%;bottom:22px;transform:translateX(-50%);max-width:calc(100vw - 28px);padding:13px 18px;border-radius:14px;background:' + (good ? '#131921' : '#991b1b') + ';color:#fff;font:700 13px/1.4 system-ui;box-shadow:0 8px 28px #0003;text-align:center';
    document.body.appendChild(node);
    window.setTimeout(function () { node.remove(); }, 3800);
  }

  document.addEventListener('click', async function (event) {
    var button = event.target.closest('button[onclick*="addToCartWithQty"]');
    if (!button) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.stopImmediatePropagation) event.stopImmediatePropagation();

    var productId = getProductId(button);
    if (!productId) {
      notify('Could not identify this product. Please refresh the page and try again.', false);
      return;
    }
    var qty = getQuantity(button);
    var title = getTitle(button);
    var original = button.innerHTML;
    button.disabled = true;
    button.innerHTML = '⏳ Adding…';
    try {
      var response = await fetch('/add_to_cart', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json' },
        body: (function () {
          var form = new FormData();
          form.append('product_id', productId);
          form.append('quantity', String(qty));
          return form;
        })()
      });
      var data = await response.json().catch(function () { return {}; });
      if (!response.ok || !data.success) {
        throw new Error(data.error || 'The item could not be added. Please check availability and try again.');
      }
      updateCartBadge(Number(data.cart_count || 0));
      notify('Added ' + title + ' × ' + qty + ' to your cart.', true);
      window.dispatchEvent(new CustomEvent('bizhub_cart_updated', {
        detail: { productId: productId, qty: qty, cart_count: data.cart_count }
      }));
      button.innerHTML = '✅ Added × ' + qty;
      window.setTimeout(function () { button.innerHTML = original; }, 1500);
    } catch (error) {
      notify(error && error.message ? error.message : 'Unable to add this item. Please try again.', false);
      button.innerHTML = original;
    } finally {
      button.disabled = false;
    }
  }, true);
})();
