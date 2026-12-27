import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { api } from "./api";

const CITIES = ["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Pune", "Chennai"];
const CUISINES = [
  "All",
  "South Indian",
  "North Indian",
  "Biryani",
  "Chinese",
  "Street Food",
  "Healthy",
  "Desserts",
  "Seafood",
];
const ALLERGEN_OPTIONS = [
  "peanut",
  "tree_nut",
  "dairy",
  "gluten",
  "soy",
  "egg",
  "shellfish",
];
const DIET_OPTIONS = ["veg", "jain", "eggetarian", "nonveg"];

const DEMO_LOGINS = [
  {
    email: "arjun.veg@twiggy.in",
    label: "Arjun Mehta",
    tag: "Bengaluru · Veg · No Peanut",
  },
  {
    email: "priya.jain@twiggy.in",
    label: "Priya Shah",
    tag: "Mumbai · Jain · No Gluten",
  },
  {
    email: "rohan.nonveg@twiggy.in",
    label: "Rohan Verma",
    tag: "Hyderabad · Non-Veg · No Shellfish",
  },
];

function renderInlineMarkdown(line, keyPrefix) {
  // Safely render **bold** and `code` into React elements without dangerouslySetInnerHTML
  const parts = line.split(/(\*\*[^*]+\*\*|`[^`]+`)/g);
  return parts.map((part, idx) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      return <strong key={`${keyPrefix}-b-${idx}`}>{part.slice(2, -2)}</strong>;
    }
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) {
      return (
        <code
          key={`${keyPrefix}-c-${idx}`}
          style={{
            background: "rgba(0,0,0,0.06)",
            padding: "0.1rem 0.35rem",
            borderRadius: "4px",
            fontSize: "0.88em",
          }}
        >
          {part.slice(1, -1)}
        </code>
      );
    }
    return <React.Fragment key={`${keyPrefix}-t-${idx}`}>{part}</React.Fragment>;
  });
}

function renderFormattedText(text) {
  if (!text) return null;
  const lines = text.split("\n");
  return lines.map((line, i) => {
    const trimmed = line.trimStart();
    const isBullet =
      trimmed.startsWith("- ") ||
      trimmed.startsWith("* ") ||
      trimmed.startsWith("• ");
    const content = isBullet ? `• ${trimmed.slice(2)}` : line;
    return (
      <React.Fragment key={`ln-${i}`}>
        {renderInlineMarkdown(content, `ln-${i}`)}
        {i < lines.length - 1 && <br />}
      </React.Fragment>
    );
  });
}

function useLightDismissDialog() {
  const ref = useRef(null);
  const pressedOutside = useRef(false);

  const isOutside = (e) => {
    const dlg = ref.current;
    if (!dlg) return false;
    const r = dlg.getBoundingClientRect();
    return (
      e.clientX < r.left ||
      e.clientX > r.right ||
      e.clientY < r.top ||
      e.clientY > r.bottom
    );
  };

  const handlers = {
    onPointerDown: (e) => {
      pressedOutside.current = isOutside(e);
    },
    onPointerUp: (e) => {
      if (pressedOutside.current && isOutside(e)) {
        ref.current?.close();
      }
      pressedOutside.current = false;
    },
  };

  return {
    ref,
    open: () => {
      if (ref.current && !ref.current.open) ref.current.showModal();
    },
    close: () => {
      if (ref.current && ref.current.open) ref.current.close();
    },
    handlers,
  };
}

function LiveOrderTracker({ orderId, token, initialOrder, onOrderUpdate }) {
  const [order, setOrder] = useState(initialOrder || null);
  const [cancelling, setCancelling] = useState(false);

  useEffect(() => {
    if (initialOrder) setOrder(initialOrder);
  }, [initialOrder]);

  useEffect(() => {
    const url = `/api/orders/${encodeURIComponent(orderId)}/stream?token=${encodeURIComponent(token)}`;
    const es = new EventSource(url);
    es.onmessage = (ev) => {
      try {
        const data = JSON.parse(ev.data);
        setOrder(data);
        onOrderUpdate?.(data);
        if (data.status === "DELIVERED" || data.status === "CANCELLED") {
          es.close();
        }
      } catch {
        // ignore parse error
      }
    };
    es.onerror = () => {
      es.close();
    };
    return () => es.close();
  }, [orderId, token]);

  if (!order) return null;

  const handleCancel = async () => {
    setCancelling(true);
    try {
      const res = await api.cancelOrder(token, order.order_id);
      setOrder(res.order);
      onOrderUpdate?.(res.order);
    } catch (err) {
      alert(err instanceof Error ? err.message : "Could not cancel order");
    } finally {
      setCancelling(false);
    }
  };

  return (
    <div className="live-order-card" role="status" aria-live="polite">
      <div className="live-order-top">
        <div>
          <div style={{ fontWeight: 800, fontSize: "0.96rem" }}>
            {order.restaurant_name} · ₹{order.total_amount}
          </div>
          <div style={{ fontSize: "0.78rem", color: "var(--text-muted)" }}>
            {order.order_id} · Delivering to {order.delivery_address}
          </div>
        </div>
        <span
          className={`order-status-pill ${
            order.status === "CANCELLED" ? "cancelled" : ""
          }`}
        >
          {order.status.replaceAll("_", " ")}
          {order.status !== "DELIVERED" &&
          order.status !== "CANCELLED" &&
          order.remaining_minutes > 0
            ? ` · ${order.remaining_minutes}m`
            : ""}
        </span>
      </div>

      {order.status !== "CANCELLED" && (
        <div className="timeline-track">
          {order.timeline.map((step) => (
            <div
              key={step.status}
              className={`timeline-node ${step.reached ? "reached" : ""}`}
            >
              <div className="timeline-bar" />
              <span className="timeline-label">{step.label}</span>
            </div>
          ))}
        </div>
      )}

      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          fontSize: "0.82rem",
          color: "var(--text-muted)",
          marginBlockStart: "0.5rem",
        }}
      >
        <span>
          {order.items.map((i) => `${i.quantity}x ${i.name}`).join(", ")}
        </span>
        {order.can_cancel && (
          <button
            type="button"
            className="ghost-btn"
            style={{
              padding: "0.25rem 0.65rem",
              fontSize: "0.78rem",
              color: "#b91c1c",
            }}
            disabled={cancelling}
            onClick={handleCancel}
          >
            {cancelling ? "Cancelling…" : "Cancel Order"}
          </button>
        )}
      </div>
    </div>
  );
}

export function App() {
  const [token, setToken] = useState(() => localStorage.getItem("twiggy_token"));
  const [user, setUser] = useState(null);
  const [authMode, setAuthMode] = useState("login");
  const [authError, setAuthError] = useState(null);
  const [authBusy, setAuthBusy] = useState(false);

  // Auth form fields
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [name, setName] = useState("");
  const [signupCity, setSignupCity] = useState("Bengaluru");
  const [signupAddress, setSignupAddress] = useState("");
  const [signupDiet, setSignupDiet] = useState("veg");
  const [signupAllergens, setSignupAllergens] = useState([]);
  const [signupBudget, setSignupBudget] = useState("500");

  // Main navigation & data
  const [activeTab, setActiveTab] = useState("genie");
  const [cart, setCart] = useState(null);
  const [favorites, setFavorites] = useState([]);
  const [ordersMap, setOrdersMap] = useState({});

  // Genie Chat state
  const [turns, setTurns] = useState([]);
  const [chatInput, setChatInput] = useState("");
  const [chatStreaming, setChatStreaming] = useState(false);
  const [highValueAckSeen, setHighValueAckSeen] = useState(false);
  const feedEndRef = useRef(null);
  const composerRef = useRef(null);

  // Explore Restaurants state
  const [restaurants, setRestaurants] = useState([]);
  const [searchQuery, setSearchQuery] = useState("");
  const [selectedCuisine, setSelectedCuisine] = useState("All");
  const [vegOnlyFilter, setVegOnlyFilter] = useState(false);
  const [activeMenu, setActiveMenu] = useState(null);
  const [cartNotice, setCartNotice] = useState(null);

  // Checkout Preview modal state
  const [pendingPreview, setPendingPreview] = useState(null);
  const [highValueChecked, setHighValueChecked] = useState(false);
  const [placingOrder, setPlacingOrder] = useState(false);

  // Profile edit state
  const [profCity, setProfCity] = useState("Bengaluru");
  const [profAddress, setProfAddress] = useState("");
  const [profDiet, setProfDiet] = useState("veg");
  const [profAllergens, setProfAllergens] = useState([]);
  const [profBudget, setProfBudget] = useState("500");
  const [mcpCopied, setMcpCopied] = useState(false);

  // Native <dialog> controllers
  const profileDialog = useLightDismissDialog();
  const menuDialog = useLightDismissDialog();
  const confirmDialog = useLightDismissDialog();
  const ordersDialog = useLightDismissDialog();
  const mcpDialog = useLightDismissDialog();

  const uid = useId();

  const refreshAllUserState = useCallback(async (tok) => {
    try {
      const [prof, crt, prefs, ords] = await Promise.all([
        api.getProfile(tok),
        api.getCart(tok),
        api.getPreferences(tok),
        api.listOrders(tok),
      ]);
      setUser(prof);
      setCart(crt);
      setFavorites(prefs.favorites);
      const map = {};
      for (const o of ords) map[o.order_id] = o;
      setOrdersMap(map);

      setProfCity(prof.city);
      setProfAddress(prof.address);
      setProfDiet(prof.diet);
      setProfAllergens(prof.allergens);
      setProfBudget(prof.budget ? String(prof.budget) : "");
    } catch {
      localStorage.removeItem("twiggy_token");
      setToken(null);
      setUser(null);
    }
  }, []);

  useEffect(() => {
    if (token) {
      refreshAllUserState(token);
    }
  }, [token, refreshAllUserState]);

  const loadRestaurants = useCallback(async () => {
    if (!token) return;
    try {
      const res = await api.searchRestaurants(token, {
        query: searchQuery.trim() || undefined,
        cuisine: selectedCuisine === "All" ? undefined : selectedCuisine,
        veg_only: vegOnlyFilter,
      });
      setRestaurants(res.restaurants);
    } catch {
      // ignore
    }
  }, [token, searchQuery, selectedCuisine, vegOnlyFilter]);

  useEffect(() => {
    if (token && user) {
      loadRestaurants();
    }
  }, [token, user?.city, selectedCuisine, vegOnlyFilter, loadRestaurants]);

  useEffect(() => {
    feedEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [turns]);

  const handleAuthSubmit = async (e) => {
    e.preventDefault();
    setAuthError(null);
    setAuthBusy(true);
    try {
      const res =
        authMode === "login"
          ? await api.login(email, password)
          : await api.signup({
              name,
              email,
              password,
              city: signupCity,
              address: signupAddress,
              diet: signupDiet,
              allergens: signupAllergens,
              budget: signupBudget ? Number(signupBudget) : null,
            });
      localStorage.setItem("twiggy_token", res.token);
      setTurns([]);
      setToken(res.token);
      setUser(res.user);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "Authentication failed");
    } finally {
      setAuthBusy(false);
    }
  };

  const handleDemoLogin = async (demoEmail) => {
    setAuthError(null);
    setAuthBusy(true);
    try {
      const res = await api.login(demoEmail, "password123");
      localStorage.setItem("twiggy_token", res.token);
      setTurns([]);
      setToken(res.token);
      setUser(res.user);
    } catch (err) {
      setAuthError(err instanceof Error ? err.message : "Demo login failed");
    } finally {
      setAuthBusy(false);
    }
  };

  const handleLogout = () => {
    localStorage.removeItem("twiggy_token");
    setToken(null);
    setUser(null);
    setTurns([]);
    setCart(null);
  };

  const sendGenieMessage = async (rawMessage) => {
    const text = (rawMessage ?? chatInput).trim();
    if (!text || !token || chatStreaming) return;

    const historyPayload = turns
      .filter((t) => !t.error && t.content.trim().length > 0)
      .map((t) => ({ role: t.role, content: t.content }));

    const userTurnId = `u_${Date.now()}`;
    const assistantTurnId = `a_${Date.now()}`;

    setChatInput("");
    if (composerRef.current) {
      composerRef.current.style.height = "auto";
    }
    setChatStreaming(true);
    setTurns((prev) => [
      ...prev,
      { id: userTurnId, role: "user", content: text },
      { id: assistantTurnId, role: "assistant", content: "", tools: [], streaming: true },
    ]);

    try {
      const resp = await fetch("/api/chat/stream", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({
          message: text,
          history: historyPayload,
          high_value_ack_seen: highValueAckSeen,
        }),
      });

      if (!resp.ok || !resp.body) {
        throw new Error(`Chat request failed (${resp.status})`);
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        let boundary = buffer.indexOf("\n\n");
        while (boundary !== -1) {
          const chunkBlock = buffer.slice(0, boundary).trim();
          buffer = buffer.slice(boundary + 2);
          boundary = buffer.indexOf("\n\n");

          if (!chunkBlock.startsWith("data:")) continue;
          const jsonStr = chunkBlock.slice(5).trim();
          if (!jsonStr) continue;

          const ev = JSON.parse(jsonStr);

          if (ev.type === "token") {
            setTurns((prev) =>
              prev.map((t) =>
                t.id === assistantTurnId
                  ? { ...t, content: t.content + (ev.content || "") }
                  : t
              )
            );
          } else if (ev.type === "tool_start") {
            const newStep = {
              id: ev.id,
              tool: ev.tool,
              label: ev.label,
              args: ev.args || {},
              running: true,
            };
            setTurns((prev) =>
              prev.map((t) =>
                t.id === assistantTurnId
                  ? { ...t, tools: [...(t.tools || []), newStep] }
                  : t
              )
            );
          } else if (ev.type === "tool_end") {
            setTurns((prev) =>
              prev.map((t) =>
                t.id === assistantTurnId
                  ? {
                      ...t,
                      tools: (t.tools || []).map((s) =>
                        s.id === ev.id
                          ? {
                              ...s,
                              running: false,
                              ok: ev.ok,
                              summary: ev.summary,
                              duration_ms: ev.duration_ms,
                            }
                          : s
                      ),
                    }
                  : t
              )
            );
          } else if (ev.type === "cart_updated" && ev.cart) {
            setCart(ev.cart);
          } else if (ev.type === "order_placed" && ev.order) {
            const placed = ev.order;
            setOrdersMap((prev) => ({ ...prev, [placed.order_id]: placed }));
            setHighValueAckSeen(false);
            setTurns((prev) =>
              prev.map((t) =>
                t.id === assistantTurnId ? { ...t, orderId: placed.order_id } : t
              )
            );
            api.getPreferences(token).then((p) => setFavorites(p.favorites));
          } else if (ev.type === "done") {
            setHighValueAckSeen(Boolean(ev.requires_high_value_ack));
            setTurns((prev) =>
              prev.map((t) =>
                t.id === assistantTurnId ? { ...t, streaming: false } : t
              )
            );
          } else if (ev.type === "error") {
            setTurns((prev) =>
              prev.map((t) =>
                t.id === assistantTurnId
                  ? { ...t, streaming: false, error: ev.message }
                  : t
              )
            );
          }
        }
      }
    } catch (err) {
      setTurns((prev) =>
        prev.map((t) =>
          t.id === assistantTurnId
            ? {
                ...t,
                streaming: false,
                error: err instanceof Error ? err.message : "Connection error",
              }
            : t
        )
      );
    } finally {
      setChatStreaming(false);
    }
  };

  const handleOpenRestaurantMenu = async (restaurantId) => {
    if (!token) return;
    try {
      const menu = await api.getMenu(token, restaurantId);
      setActiveMenu(menu);
      menuDialog.open();
    } catch (err) {
      alert(err instanceof Error ? err.message : "Could not load menu");
    }
  };

  const handleCartMutate = async (dishId, qty, action) => {
    if (!token) return;
    setCartNotice(null);
    try {
      const res = await api.mutateCart(token, dishId, qty, action);
      setCart(res.cart);
    } catch (err) {
      setCartNotice(err instanceof Error ? err.message : "Blocked by safety guardrail");
    }
  };

  const handleOpenCheckoutPreview = async () => {
    if (!token) return;
    try {
      const preview = await api.previewOrder(token);
      setPendingPreview(preview);
      setHighValueChecked(false);
      confirmDialog.open();
    } catch (err) {
      setCartNotice(err instanceof Error ? err.message : "Could not preview order");
    }
  };

  const handleConfirmPlaceOrder = async () => {
    if (!token || !pendingPreview) return;
    setPlacingOrder(true);
    try {
      const res = await api.placeOrder(
        token,
        pendingPreview.confirmation_id,
        pendingPreview.requires_high_value_reconfirmation ? highValueChecked : false
      );
      confirmDialog.close();
      setPendingPreview(null);
      const freshCart = await api.getCart(token);
      setCart(freshCart);
      setOrdersMap((prev) => ({ ...prev, [res.order.order_id]: res.order }));
      const prefs = await api.getPreferences(token);
      setFavorites(prefs.favorites);

      setActiveTab("genie");
      setTurns((prev) => [
        ...prev,
        {
          id: `ord_${Date.now()}`,
          role: "assistant",
          content: res.message,
          orderId: res.order.order_id,
        },
      ]);
    } catch (err) {
      alert(err instanceof Error ? err.message : "Could not place order");
    } finally {
      setPlacingOrder(false);
    }
  };

  const handleSaveProfile = async (e) => {
    e.preventDefault();
    if (!token) return;
    try {
      const updated = await api.updateProfile(token, {
        city: profCity,
        address: profAddress,
        diet: profDiet,
        allergens: profAllergens,
        budget: profBudget ? Number(profBudget) : null,
      });
      setUser(updated);
      const freshCart = await api.getCart(token);
      setCart(freshCart);
      profileDialog.close();
    } catch (err) {
      alert(err instanceof Error ? err.message : "Could not update profile");
    }
  };

  if (!token || !user) {
    return (
      <main className="auth-screen">
        <div className="auth-card">
          <div style={{ marginBlockEnd: "1.25rem" }}>
            <div className="brand-mark" style={{ fontSize: "2rem" }}>
              twiggy
            </div>
            <p style={{ margin: "0.25rem 0 0", color: "var(--text-muted)", fontSize: "0.92rem" }}>
              Order safely with Genie AI — tailored to your diet &amp; allergies.
            </p>
          </div>

          <div className="nav-tabs" style={{ marginBlockEnd: "1.1rem", inlineSize: "100%" }}>
            <button
              type="button"
              className={`nav-tab ${authMode === "login" ? "active" : ""}`}
              style={{ flex: 1 }}
              onClick={() => {
                setAuthMode("login");
                setAuthError(null);
              }}
            >
              Log in
            </button>
            <button
              type="button"
              className={`nav-tab ${authMode === "signup" ? "active" : ""}`}
              style={{ flex: 1 }}
              onClick={() => {
                setAuthMode("signup");
                setAuthError(null);
              }}
            >
              Create account
            </button>
          </div>

          {authError && (
            <div className="error-alert" role="alert">
              {authError}
            </div>
          )}

          <form onSubmit={handleAuthSubmit} method="post" action="/api/auth/login">
            {authMode === "signup" && (
              <div className="form-field">
                <label htmlFor={`${uid}-name`}>Full name *</label>
                <input
                  id={`${uid}-name`}
                  name="name"
                  type="text"
                  autoComplete="name"
                  required
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                />
              </div>
            )}

            <div className="form-field">
              <label htmlFor={`${uid}-email`}>Email *</label>
              <input
                id={`${uid}-email`}
                name="email"
                type="email"
                autoComplete="email"
                autoCapitalize="none"
                autoCorrect="off"
                spellCheck={false}
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
              />
            </div>

            <div className="form-field">
              <label htmlFor={`${uid}-password`}>Password * (6+ characters)</label>
              <input
                id={`${uid}-password`}
                name="password"
                type="password"
                autoComplete={authMode === "login" ? "current-password" : "new-password"}
                minLength={6}
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </div>

            {authMode === "signup" && (
              <>
                <div className="form-field">
                  <label htmlFor={`${uid}-city`}>City</label>
                  <select
                    id={`${uid}-city`}
                    name="city"
                    value={signupCity}
                    onChange={(e) => setSignupCity(e.target.value)}
                  >
                    {CITIES.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="form-field">
                  <label htmlFor={`${uid}-addr`}>Delivery address</label>
                  <input
                    id={`${uid}-addr`}
                    name="address"
                    type="text"
                    autoComplete="street-address"
                    placeholder="e.g. 12 MG Road, Indiranagar"
                    value={signupAddress}
                    onChange={(e) => setSignupAddress(e.target.value)}
                  />
                </div>

                <fieldset className="form-fieldset">
                  <legend>Dietary preference</legend>
                  <div className="choice-grid">
                    {DIET_OPTIONS.map((d) => (
                      <label key={d} className="choice-item" htmlFor={`${uid}-sd-${d}`}>
                        <input
                          id={`${uid}-sd-${d}`}
                          type="radio"
                          name="diet"
                          value={d}
                          checked={signupDiet === d}
                          onChange={() => setSignupDiet(d)}
                        />
                        {d === "nonveg" ? "Non-Veg" : d.charAt(0).toUpperCase() + d.slice(1)}
                      </label>
                    ))}
                  </div>
                </fieldset>

                <fieldset className="form-fieldset">
                  <legend>Allergies (never added to cart)</legend>
                  <div className="choice-grid">
                    {ALLERGEN_OPTIONS.map((al) => (
                      <label key={al} className="choice-item" htmlFor={`${uid}-sa-${al}`}>
                        <input
                          id={`${uid}-sa-${al}`}
                          type="checkbox"
                          name="allergens"
                          value={al}
                          checked={signupAllergens.includes(al)}
                          onChange={(e) =>
                            setSignupAllergens((prev) =>
                              e.target.checked ? [...prev, al] : prev.filter((x) => x !== al)
                            )
                          }
                        />
                        {al.replace("_", " ")}
                      </label>
                    ))}
                  </div>
                </fieldset>

                <div className="form-field">
                  <label htmlFor={`${uid}-budget`}>Default budget (₹)</label>
                  <input
                    id={`${uid}-budget`}
                    name="budget"
                    type="text"
                    inputMode="numeric"
                    value={signupBudget}
                    onChange={(e) => setSignupBudget(e.target.value.replace(/\D/g, ""))}
                  />
                </div>
              </>
            )}

            <button
              type="submit"
              className="primary-btn"
              style={{ inlineSize: "100%" }}
              disabled={authBusy}
            >
              {authBusy
                ? "Signing in…"
                : authMode === "login"
                ? "Log in to Twiggy"
                : "Create Twiggy account"}
            </button>
          </form>

          <div className="demo-accounts">
            <div style={{ fontSize: "0.78rem", fontWeight: 700, color: "var(--text-muted)" }}>
              QUICK DEMO ACCOUNTS (1-CLICK LOGIN)
            </div>
            {DEMO_LOGINS.map((d) => (
              <button
                key={d.email}
                type="button"
                className="demo-btn"
                disabled={authBusy}
                onClick={() => handleDemoLogin(d.email)}
              >
                <span style={{ fontWeight: 700 }}>{d.label}</span>
                <span style={{ color: "var(--text-muted)", fontSize: "0.78rem" }}>{d.tag}</span>
              </button>
            ))}
          </div>
        </div>
      </main>
    );
  }

  const cartQtyByDish = {};
  for (const line of cart?.items || []) {
    cartQtyByDish[line.dish_id] = line.quantity;
  }

  const activeOrdersCount = Object.values(ordersMap).filter(
    (o) => o.status !== "DELIVERED" && o.status !== "CANCELLED"
  ).length;

  const mcpEndpointUrl = `${window.location.origin}/mcp`;
  const mcpConfigSnippet = JSON.stringify(
    {
      mcpServers: {
        "twiggy-genie": {
          url: mcpEndpointUrl,
          headers: {
            Authorization: `Bearer ${token}`,
          },
        },
      },
    },
    null,
    2
  );

  const starterPrompts =
    user.diet === "jain"
      ? [
          "Get me a light Jain lunch",
          "Jain food, gluten free under ₹350",
          "Something nice for dinner",
          "Track my latest order",
        ]
      : user.diet === "nonveg"
      ? [
          "Chicken biryani for two",
          "Spicy meal under ₹350 arriving in 35 minutes",
          "Dessert under ₹150",
          "Track my latest order",
        ]
      : [
          "Order something spicy under ₹300 that arrives in 30 minutes",
          "A vegetarian dinner without dairy under ₹350",
          "A dessert under ₹150",
          "Something nice",
        ];

  return (
    <>
      <header className="topbar">
        <div className="topbar-inner">
          <span className="brand-mark">twiggy</span>

          <button
            type="button"
            className="location-pill"
            onClick={profileDialog.open}
            title="Change delivery address or dietary preferences"
          >
            <span className="location-pin">📍</span>
            <span>{user.city}</span>
            <span style={{ color: "var(--text-muted)", fontWeight: 400 }}>
              · {user.address.split(",")[0]}
            </span>
            <span style={{ fontSize: "0.75rem", color: "var(--text-muted)" }}>▾</span>
          </button>

          <nav className="nav-tabs" aria-label="Primary views">
            <button
              type="button"
              className={`nav-tab ${activeTab === "genie" ? "active" : ""}`}
              onClick={() => setActiveTab("genie")}
            >
              Ask Genie
            </button>
            <button
              type="button"
              className={`nav-tab ${activeTab === "explore" ? "active" : ""}`}
              onClick={() => setActiveTab("explore")}
            >
              🍽️ Explore ({restaurants.length})
            </button>
          </nav>

          <div className="topbar-right">
            <button
              type="button"
              className={`diet-chip ${user.diet === "nonveg" ? "nonveg" : ""}`}
              onClick={profileDialog.open}
            >
              <span>{user.diet.toUpperCase()}</span>
              {user.allergens.length > 0 && (
                <span>· No {user.allergens.join(", ")}</span>
              )}
              {user.budget && <span>· ₹{user.budget}</span>}
            </button>

            <button
              type="button"
              className="ghost-btn"
              onClick={async () => {
                const latest = await api.listOrders(token);
                const map = {};
                for (const o of latest) map[o.order_id] = o;
                setOrdersMap(map);
                ordersDialog.open();
              }}
            >
              Orders{activeOrdersCount > 0 ? ` (${activeOrdersCount} live)` : ""}
            </button>

            <button type="button" className="ghost-btn" onClick={mcpDialog.open}>
              Connect AI (MCP)
            </button>

            <button type="button" className="ghost-btn" onClick={handleLogout}>
              Log out
            </button>
          </div>
        </div>
      </header>

      <main className="workspace">
        {activeTab === "genie" ? (
          <section className="genie-shell" aria-label="Genie ordering assistant">
            <div className="genie-feed">
              {turns.length === 0 ? (
                <div className="genie-welcome">
                  <div className="genie-badge">Twiggy Genie AI</div>
                  <h2>Hi {user.name.split(" ")[0]}, what can I get you today?</h2>
                  <p>
                    Every recommendation in <strong>{user.city}</strong> automatically
                    respects your <strong>{user.diet}</strong> preference
                    {user.allergens.length > 0
                      ? ` and blocks ${user.allergens.join(", ")}`
                      : ""}
                    .
                  </p>

                  {favorites.length > 0 && (
                    <div className="usual-box">
                      <div className="usual-title">Reorder your usual</div>
                      <div className="usual-chips">
                        {favorites.map((fav) => (
                          <button
                            key={fav.dish_id}
                            type="button"
                            className="prompt-chip"
                            onClick={() =>
                              sendGenieMessage(
                                `Order my usual ${fav.dish_name} from ${fav.restaurant_name}`
                              )
                            }
                          >
                            ↻ {fav.dish_name} · {fav.restaurant_name} (₹{fav.unit_price})
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  <div className="prompt-Grid">
                    {starterPrompts.map((p) => (
                      <button
                        key={p}
                        type="button"
                        className="prompt-chip"
                        onClick={() => sendGenieMessage(p)}
                      >
                        {p}
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                turns.map((turn) => (
                  <div key={turn.id} className={`turn-row ${turn.role}`}>
                    {turn.tools && turn.tools.length > 0 && (
                      <details className="tool-trace-bar">
                        <summary>
                          <span
                            className={`step-dot ${
                              turn.tools.some((s) => s.running) ? "running" : ""
                            }`}
                          />
                          <span>
                            {turn.tools.some((s) => s.running)
                              ? turn.tools.find((s) => s.running)?.label || "Working…"
                              : turn.tools.map((s) => s.label).join(" · ")}
                          </span>
                          <span style={{ fontSize: "0.72rem", opacity: 0.7 }}>▾</span>
                        </summary>
                        <div className="tool-steps-expanded">
                          {turn.tools.map((s) => (
                            <div key={s.id} className="tool-step-line">
                              <span>
                                <span
                                  className={`step-dot ${
                                    s.running
                                      ? "running"
                                      : s.ok === false
                                      ? "blocked"
                                      : ""
                                  }`}
                                  style={{ marginInlineEnd: "0.4rem" }}
                                />
                                <strong>{s.tool}</strong>
                                {s.summary ? ` — ${s.summary}` : ""}
                              </span>
                              {s.duration_ms !== undefined && (
                                <span style={{ color: "var(--text-light)" }}>
                                  {Math.round(s.duration_ms)}ms
                                </span>
                              )}
                            </div>
                          ))}
                        </div>
                      </details>
                    )}

                    {(turn.content || turn.streaming) && (
                      <div className="bubble">
                        {turn.content
                          ? renderFormattedText(turn.content)
                          : turn.streaming
                          ? "Thinking…"
                          : ""}
                      </div>
                    )}

                    {turn.error && (
                      <div className="error-alert" role="alert">
                        {turn.error}
                      </div>
                    )}

                    {turn.orderId && (
                      <LiveOrderTracker
                        orderId={turn.orderId}
                        token={token}
                        initialOrder={ordersMap[turn.orderId]}
                        onOrderUpdate={(o) =>
                          setOrdersMap((prev) => ({ ...prev, [o.order_id]: o }))
                        }
                      />
                    )}
                  </div>
                ))
              )}
              <div ref={feedEndRef} />
            </div>

            <form
              className="genie-composer"
              onSubmit={(e) => {
                e.preventDefault();
                sendGenieMessage();
              }}
            >
              <label
                htmlFor={`${uid}-chat`}
                style={{
                  position: "absolute",
                  clipPath: "inset(50%)",
                  inlineSize: 1,
                  blockSize: 1,
                  overflow: "hidden",
                }}
              >
                Ask Genie to find or order food
              </label>
              <textarea
                ref={composerRef}
                id={`${uid}-chat`}
                name="message"
                rows={1}
                className="composer-input"
                placeholder={`Ask Genie in ${user.city}… (e.g. "spicy veg meal under ₹300" or "make it two")`}
                value={chatInput}
                onChange={(e) => {
                  setChatInput(e.target.value);
                  const el = e.target;
                  el.style.height = "auto";
                  el.style.height = `${Math.min(el.scrollHeight, 140)}px`;
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                    e.preventDefault();
                    sendGenieMessage();
                  }
                }}
              />
              <button
                type="submit"
                className="primary-btn"
                style={{ borderRadius: "999px", paddingInline: "1.35rem" }}
                disabled={chatStreaming || !chatInput.trim()}
              >
                {chatStreaming ? "…" : "Send"}
              </button>
            </form>
          </section>
        ) : (
          <section className="explore-pane" aria-label="Explore restaurants">
            <search className="search-bar-card">
              <form
                action="/api/restaurants"
                method="get"
                onSubmit={(e) => {
                  e.preventDefault();
                  loadRestaurants();
                }}
              >
                <div className="search-row">
                  <label
                    htmlFor={`${uid}-rest-q`}
                    style={{
                      position: "absolute",
                      clipPath: "inset(50%)",
                      inlineSize: 1,
                      blockSize: 1,
                      overflow: "hidden",
                    }}
                  >
                    Search restaurants or dishes
                  </label>
                  <input
                    id={`${uid}-rest-q`}
                    name="query"
                    type="search"
                    className="search-input"
                    placeholder={`Search dishes or restaurants in ${user.city}…`}
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                  />
                  <label
                    className="choice-item"
                    htmlFor={`${uid}-veg-only`}
                    style={{ paddingInline: "0.5rem" }}
                  >
                    <input
                      id={`${uid}-veg-only`}
                      type="checkbox"
                      checked={vegOnlyFilter}
                      onChange={(e) => setVegOnlyFilter(e.target.checked)}
                    />
                    Pure Veg
                  </label>
                  <button type="submit" className="primary-btn">
                    Search
                  </button>
                </div>

                <div className="cuisine-pills">
                  {CUISINES.map((c) => (
                    <button
                      key={c}
                      type="button"
                      className={`filter-pill ${selectedCuisine === c ? "active" : ""}`}
                      onClick={() => setSelectedCuisine(c)}
                    >
                      {c}
                    </button>
                  ))}
                </div>
              </form>
            </search>

            <div className="rest-grid">
              {restaurants.map((r) => (
                <article
                  key={r.id}
                  className={`rest-card ${!r.is_open ? "closed" : ""}`}
                  onClick={() => handleOpenRestaurantMenu(r.id)}
                >
                  <div className="rest-card-top">
                    <div className="rest-name">{r.name}</div>
                    <span className="rating-badge">{r.rating.toFixed(1)} ★</span>
                  </div>
                  <div className="rest-sub">
                    {r.cuisine} · {"₹".repeat(r.price_band)}
                  </div>
                  <div className="rest-sub" style={{ fontSize: "0.8rem" }}>
                    {r.description}
                  </div>
                  <div className="rest-meta-footer">
                    <span>
                      {r.is_open ? `~${r.estimated_eta_minutes} mins` : "Closed now"} ·{" "}
                      {r.distance_km} km
                    </span>
                    <span style={{ color: "var(--veg)" }}>
                      {r.safe_dish_count} safe dishes
                    </span>
                  </div>
                </article>
              ))}
            </div>
          </section>
        )}

        <aside className="cart-panel" aria-label="Your live cart">
          <div className="cart-title-row">
            <h3>Your Cart</h3>
            {cart && cart.items.length > 0 && (
              <button
                type="button"
                className="ghost-btn"
                style={{ padding: "0.2rem 0.55rem", fontSize: "0.75rem" }}
                onClick={async () => {
                  const cleared = await api.clearCart(token);
                  setCart(cleared);
                  setCartNotice(null);
                }}
              >
                Clear
              </button>
            )}
          </div>

          {cartNotice && (
            <div className="error-alert" role="alert">
              {cartNotice}
            </div>
          )}

          {!cart || cart.items.length === 0 ? (
            <div className="cart-empty">
              <div style={{ fontSize: "2rem", marginBlockEnd: "0.4rem" }}>🛍️</div>
              <div style={{ fontWeight: 600, color: "var(--text)" }}>
                Your cart is empty
              </div>
              <p style={{ margin: "0.3rem 0 0", fontSize: "0.82rem" }}>
                Ask Genie to pick a meal or add dishes from Explore.
              </p>
            </div>
          ) : (
            <>
              <div className="cart-rest-meta">
                <div className="cart-rest-name">{cart.restaurant_name}</div>
                <div className="cart-eta-sub">
                  🕒 {cart.eta_minutes}–{cart.eta_minutes + 5} mins ·{" "}
                  {Number(cart.distance_km).toFixed(1)} km away
                </div>
              </div>

              <div>
                {cart.items.map((item) => (
                  <div key={item.dish_id} className="cart-item-row">
                    <div className="cart-item-info">
                      <span className={`diet-icon ${item.veg_type}`} />
                      <div>
                        <div className="cart-item-name">{item.name}</div>
                        <div className="cart-item-price">
                          ₹{item.unit_price} × {item.quantity} = ₹{item.line_total}
                        </div>
                      </div>
                    </div>
                    <div className="qty-stepper">
                      <button
                        type="button"
                        aria-label={`Decrease quantity of ${item.name}`}
                        onClick={() =>
                          handleCartMutate(item.dish_id, item.quantity - 1, "set")
                        }
                      >
                        −
                      </button>
                      <span>{item.quantity}</span>
                      <button
                        type="button"
                        aria-label={`Increase quantity of ${item.name}`}
                        onClick={() =>
                          handleCartMutate(item.dish_id, item.quantity + 1, "set")
                        }
                      >
                        +
                      </button>
                    </div>
                  </div>
                ))}
              </div>

              {cart.budget_warning && (
                <div className="notice-banner">{cart.budget_warning}</div>
              )}
              {cart.exceeds_2000_threshold && (
                <div className="notice-banner">
                  Order exceeds ₹2,000 — an extra confirmation step will be shown before
                  placing.
                </div>
              )}

              <div className="cart-bill">
                <div className="bill-line">
                  <span>Item total</span>
                  <span>₹{cart.total_amount}</span>
                </div>
                <div className="bill-line">
                  <span>Delivery partner fee</span>
                  <span style={{ color: "var(--green)", fontWeight: 700 }}>FREE</span>
                </div>
                <div className="bill-line total">
                  <span>To Pay</span>
                  <span>₹{cart.total_amount}</span>
                </div>
              </div>

              <button
                type="button"
                className="primary-btn"
                style={{ inlineSize: "100%", marginBlockStart: "1rem" }}
                onClick={handleOpenCheckoutPreview}
              >
                Preview &amp; Confirm Order · ₹{cart.total_amount}
              </button>
            </>
          )}
        </aside>
      </main>

      {/* 1. Profile & Safety Preferences Modal */}
      <dialog
        ref={profileDialog.ref}
        aria-labelledby={`${uid}-prof-title`}
        {...profileDialog.handlers}
      >
        <div className="dialog-inner">
          <div className="dialog-header">
            <h1 id={`${uid}-prof-title`}>Delivery &amp; Dietary Preferences</h1>
            <button
              type="button"
              className="icon-close-btn"
              aria-label="Close preferences"
              onClick={profileDialog.close}
            >
              ✕
            </button>
          </div>

          <form onSubmit={handleSaveProfile}>
            <div className="form-field">
              <label htmlFor={`${uid}-p-city`}>City</label>
              <select
                id={`${uid}-p-city`}
                name="city"
                value={profCity}
                onChange={(e) => setProfCity(e.target.value)}
              >
                {CITIES.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
            </div>

            <div className="form-field">
              <label htmlFor={`${uid}-p-addr`}>Delivery address</label>
              <input
                id={`${uid}-p-addr`}
                name="address"
                type="text"
                autoComplete="street-address"
                required
                value={profAddress}
                onChange={(e) => setProfAddress(e.target.value)}
              />
            </div>

            <fieldset className="form-fieldset">
              <legend>Diet (enforced in code on all orders)</legend>
              <div className="choice-grid">
                {DIET_OPTIONS.map((d) => (
                  <label key={d} className="choice-item" htmlFor={`${uid}-pd-${d}`}>
                    <input
                      id={`${uid}-pd-${d}`}
                      type="radio"
                      name="profile_diet"
                      value={d}
                      checked={profDiet === d}
                      onChange={() => setProfDiet(d)}
                    />
                    {d === "nonveg" ? "Non-Veg" : d.charAt(0).toUpperCase() + d.slice(1)}
                  </label>
                ))}
              </div>
            </fieldset>

            <fieldset className="form-fieldset">
              <legend>Allergens to block</legend>
              <div className="choice-grid">
                {ALLERGEN_OPTIONS.map((al) => (
                  <label key={al} className="choice-item" htmlFor={`${uid}-pa-${al}`}>
                    <input
                      id={`${uid}-pa-${al}`}
                      type="checkbox"
                      checked={profAllergens.includes(al)}
                      onChange={(e) =>
                        setProfAllergens((prev) =>
                          e.target.checked
                            ? [...prev, al]
                            : prev.filter((x) => x !== al)
                        )
                      }
                    />
                    {al.replace("_", " ")}
                  </label>
                ))}
              </div>
            </fieldset>

            <div className="form-field">
              <label htmlFor={`${uid}-p-budget`}>Default budget (₹)</label>
              <input
                id={`${uid}-p-budget`}
                name="budget"
                type="text"
                inputMode="numeric"
                value={profBudget}
                onChange={(e) => setProfBudget(e.target.value.replace(/\D/g, ""))}
              />
            </div>

            <button type="submit" className="primary-btn" style={{ inlineSize: "100%" }}>
              Save preferences
            </button>
          </form>
        </div>
      </dialog>

      {/* 2. Restaurant Menu Modal */}
      <dialog
        ref={menuDialog.ref}
        className="dialog-wide"
        aria-labelledby={`${uid}-menu-title`}
        {...menuDialog.handlers}
      >
        <div className="dialog-inner">
          {activeMenu && (
            <>
              <div className="dialog-header">
                <div>
                  <h1 id={`${uid}-menu-title`}>{activeMenu.restaurant_name}</h1>
                  <div style={{ fontSize: "0.84rem", color: "var(--text-muted)" }}>
                    {activeMenu.cuisine} · {activeMenu.distance_km} km away ·{" "}
                    {activeMenu.is_open ? "Open now" : "Currently closed"}
                  </div>
                </div>
                <button
                  type="button"
                  className="icon-close-btn"
                  aria-label="Close menu"
                  onClick={menuDialog.close}
                >
                  ✕
                </button>
              </div>

              <div className="menu-list">
                {activeMenu.dishes.map((d) => {
                  const qty = cartQtyByDish[d.id] || 0;
                  return (
                    <div
                      key={d.id}
                      className={`menu-dish-card ${!d.is_safe_for_user ? "unsafe" : ""}`}
                    >
                      <div>
                        <div style={{ display: "flex", alignItems: "center", gap: "0.45rem" }}>
                          <span className={`diet-icon ${d.veg_type}`} />
                          <strong>{d.name}</strong>
                          <span style={{ fontSize: "0.8rem", color: "var(--green)", fontWeight: 700 }}>
                            {d.rating.toFixed(1)}★
                          </span>
                        </div>
                        <div style={{ fontWeight: 700, fontSize: "0.9rem", marginBlockStart: "0.15rem" }}>
                          ₹{d.price}{" "}
                          <span style={{ fontWeight: 400, fontSize: "0.78rem", color: "var(--text-muted)" }}>
                            · ~{d.eta_minutes} mins · Spice {d.spice_level}/5
                          </span>
                        </div>
                        <div className="dish-tags">
                          {d.jain_friendly && <span className="micro-tag jain">Jain Friendly</span>}
                          {d.allergens.map((a) => (
                            <span key={a} className="micro-tag">
                              Contains {a.replace("_", " ")}
                            </span>
                          ))}
                          {d.blocked_reasons.map((br) => (
                            <span key={br} className="micro-tag warn">
                              Blocked: {br}
                            </span>
                          ))}
                        </div>
                      </div>

                      <div>
                        {!activeMenu.is_open ? (
                          <span className="micro-tag">Closed</span>
                        ) : !d.is_safe_for_user ? (
                          <span className="micro-tag warn">Unsafe</span>
                        ) : qty === 0 ? (
                          <button
                            type="button"
                            className="ghost-btn"
                            style={{
                              borderColor: "var(--brand-border)",
                              color: "var(--brand)",
                              fontWeight: 800,
                            }}
                            onClick={() => handleCartMutate(d.id, 1, "add")}
                          >
                            ADD +
                          </button>
                        ) : (
                          <div className="qty-stepper">
                            <button
                              type="button"
                              onClick={() => handleCartMutate(d.id, qty - 1, "set")}
                            >
                              −
                            </button>
                            <span>{qty}</span>
                            <button
                              type="button"
                              onClick={() => handleCartMutate(d.id, qty + 1, "set")}
                            >
                              +
                            </button>
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            </>
          )}
        </div>
      </dialog>

      {/* 3. Two-Step Order Confirmation Modal */}
      <dialog
        ref={confirmDialog.ref}
        aria-labelledby={`${uid}-conf-title`}
        {...confirmDialog.handlers}
      >
        <div className="dialog-inner">
          {pendingPreview && (
            <>
              <div className="dialog-header">
                <h1 id={`${uid}-conf-title`}>Confirm Your Order</h1>
                <button
                  type="button"
                  className="icon-close-btn"
                  aria-label="Cancel confirmation"
                  onClick={confirmDialog.close}
                >
                  ✕
                </button>
              </div>

              <div style={{ fontSize: "0.9rem", marginBlockEnd: "0.9rem" }}>
                <div>
                  <strong>{pendingPreview.cart.restaurant_name}</strong> →{" "}
                  {pendingPreview.delivery_address}
                </div>
                <div style={{ color: "var(--text-muted)", fontSize: "0.82rem" }}>
                  Estimated delivery: ~{pendingPreview.cart.eta_minutes} mins
                </div>
              </div>

              <div
                style={{
                  border: "1px solid var(--border)",
                  borderRadius: "var(--radius-sm)",
                  padding: "0.75rem",
                  marginBlockEnd: "0.9rem",
                }}
              >
                {pendingPreview.cart.items.map((it) => (
                  <div
                    key={it.dish_id}
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      fontSize: "0.88rem",
                      paddingBlock: "0.2rem",
                    }}
                  >
                    <span>
                      {it.quantity} × {it.name}
                    </span>
                    <strong>₹{it.line_total}</strong>
                  </div>
                ))}
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    borderBlockStart: "1px solid var(--border)",
                    marginBlockStart: "0.5rem",
                    paddingBlockStart: "0.5rem",
                    fontWeight: 800,
                  }}
                >
                  <span>Total Payable</span>
                  <span>₹{pendingPreview.cart.total_amount}</span>
                </div>
              </div>

              {pendingPreview.requires_high_value_reconfirmation && (
                <label
                  className="notice-banner"
                  htmlFor={`${uid}-hv-chk`}
                  style={{
                    display: "flex",
                    gap: "0.55rem",
                    alignItems: "flex-start",
                    cursor: "pointer",
                    marginBlockEnd: "0.9rem",
                  }}
                >
                  <input
                    id={`${uid}-hv-chk`}
                    type="checkbox"
                    checked={highValueChecked}
                    onChange={(e) => setHighValueChecked(e.target.checked)}
                    style={{ marginBlockStart: "3px", accentColor: "var(--brand)" }}
                  />
                  <span>
                    <strong>High-value order above ₹2,000:</strong> Yes, I re-confirm
                    placing this order of ₹{pendingPreview.cart.total_amount}.
                  </span>
                </label>
              )}

              <div style={{ display: "flex", gap: "0.65rem", justifyContent: "flex-end" }}>
                <button type="button" className="ghost-btn" onClick={confirmDialog.close}>
                  Back to Cart
                </button>
                <button
                  type="button"
                  className="primary-btn"
                  disabled={
                    placingOrder ||
                    (pendingPreview.requires_high_value_reconfirmation && !highValueChecked)
                  }
                  onClick={handleConfirmPlaceOrder}
                >
                  {placingOrder
                    ? "Placing…"
                    : `Place Order · ₹${pendingPreview.cart.total_amount}`}
                </button>
              </div>
            </>
          )}
        </div>
      </dialog>

      {/* 4. Orders History & Live Status Modal */}
      <dialog
        ref={ordersDialog.ref}
        className="dialog-wide"
        aria-labelledby={`${uid}-orders-title`}
        {...ordersDialog.handlers}
      >
        <div className="dialog-inner">
          <div className="dialog-header">
            <h1 id={`${uid}-orders-title`}>Your Orders</h1>
            <button
              type="button"
              className="icon-close-btn"
              aria-label="Close orders"
              onClick={ordersDialog.close}
            >
              ✕
            </button>
          </div>

          {Object.keys(ordersMap).length === 0 ? (
            <p style={{ color: "var(--text-muted)" }}>No orders placed yet.</p>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: "0.9rem" }}>
              {Object.values(ordersMap)
                .sort((a, b) => b.placed_at.localeCompare(a.placed_at))
                .map((ord) => (
                  <LiveOrderTracker
                    key={ord.order_id}
                    orderId={ord.order_id}
                    token={token}
                    initialOrder={ord}
                    onOrderUpdate={(updated) =>
                      setOrdersMap((prev) => ({ ...prev, [updated.order_id]: updated }))
                    }
                  />
                ))}
            </div>
          )}
        </div>
      </dialog>

      {/* 5. Connect Claude / Cursor / MCP Inspector Modal */}
      <dialog
        ref={mcpDialog.ref}
        className="dialog-wide"
        aria-labelledby={`${uid}-mcp-title`}
        {...mcpDialog.handlers}
      >
        <div className="dialog-inner">
          <div className="dialog-header">
            <h1 id={`${uid}-mcp-title`}>Order from Claude, Cursor or MCP Inspector</h1>
            <button
              type="button"
              className="icon-close-btn"
              aria-label="Close MCP instructions"
              onClick={mcpDialog.close}
            >
              ✕
            </button>
          </div>

          <p style={{ margin: "0 0 0.9rem", fontSize: "0.9rem", color: "var(--text-muted)" }}>
            Connect any Streamable HTTP MCP assistant directly to your Twiggy profile (
            <strong>{user.city}</strong> · <strong>{user.diet}</strong>
            {user.allergens.length > 0 ? ` · blocks ${user.allergens.join(", ")}` : ""}).
          </p>

          <div style={{ fontSize: "0.82rem", fontWeight: 700, marginBlockEnd: "0.3rem" }}>
            Streamable HTTP Endpoint
          </div>
          <pre className="code-block">{mcpEndpointUrl}</pre>

          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              marginBlockStart: "0.9rem",
              marginBlockEnd: "0.3rem",
            }}
          >
            <span style={{ fontSize: "0.82rem", fontWeight: 700 }}>
              MCP Client Configuration JSON
            </span>
            <button
              type="button"
              className="ghost-btn"
              style={{ padding: "0.25rem 0.65rem", fontSize: "0.78rem" }}
              onClick={() => {
                navigator.clipboard.writeText(mcpConfigSnippet);
                setMcpCopied(true);
                setTimeout(() => setMcpCopied(false), 2000);
              }}
            >
              {mcpCopied ? "✓ Copied" : "Copy JSON"}
            </button>
          </div>
          <pre className="code-block">{mcpConfigSnippet}</pre>
        </div>
      </dialog>
    </>
  );
}
