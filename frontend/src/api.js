async function apiFetch(path, token, init = {}) {
  const headers = {
    "Content-Type": "application/json",
    ...(init.headers || {}),
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  const resp = await fetch(path, { ...init, headers });
  if (!resp.ok) {
    let msg = `Request failed (${resp.status})`;
    try {
      const body = await resp.json();
      if (typeof body.detail === "string") msg = body.detail;
      else if (body.detail?.message) msg = body.detail.message;
    } catch {
      // ignore json parse error
    }
    throw new Error(msg);
  }
  return resp.json();
}

export const api = {
  login: (email, password) =>
    apiFetch("/api/auth/login", null, {
      method: "POST",
      body: JSON.stringify({ email, password }),
    }),

  signup: (payload) =>
    apiFetch("/api/auth/signup", null, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  getProfile: (token) => apiFetch("/api/profile", token),

  updateProfile: (token, payload) =>
    apiFetch("/api/profile", token, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),

  getPreferences: (token) => apiFetch("/api/profile/preferences", token),

  searchRestaurants: (token, params = {}) => {
    const qs = new URLSearchParams();
    if (params.query) qs.set("query", params.query);
    if (params.cuisine) qs.set("cuisine", params.cuisine);
    if (params.veg_only) qs.set("veg_only", "true");
    qs.set("include_closed", "true");
    qs.set("limit", "20");
    return apiFetch(`/api/restaurants?${qs.toString()}`, token);
  },

  getMenu: (token, restaurantId, safeOnly = false) =>
    apiFetch(
      `/api/restaurants/${encodeURIComponent(restaurantId)}/menu?safe_only=${safeOnly}`,
      token
    ),

  getCart: (token) => apiFetch("/api/cart", token),

  mutateCart: (token, dish_id, quantity, action = "add") =>
    apiFetch("/api/cart/items", token, {
      method: "POST",
      body: JSON.stringify({ dish_id, quantity, action }),
    }),

  clearCart: (token) => apiFetch("/api/cart", token, { method: "DELETE" }),

  previewOrder: (token) =>
    apiFetch("/api/orders/preview", token, { method: "POST" }),

  placeOrder: (token, confirmation_id, high_value_confirmed = false) =>
    apiFetch("/api/orders", token, {
      method: "POST",
      body: JSON.stringify({ confirmation_id, high_value_confirmed }),
    }),

  listOrders: (token) => apiFetch("/api/orders", token),

  cancelOrder: (token, orderId) =>
    apiFetch(`/api/orders/${encodeURIComponent(orderId)}/cancel`, token, {
      method: "POST",
    }),
};
