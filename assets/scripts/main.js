// vercel.json sends /api/* to the backend, so the site and API share one address
export const API_URL = "/api";
//Reece needed this, commenting out for commit
//export const API_URL = window.location.hostname === "localhost"
//        ? "http://localhost:8000/api"
//        : "/api";

const loginForm = document.getElementById("login-form");
const registerForm = document.getElementById("register-form");
const navUsername = document.getElementById("nav-username");
let userRole = null;


function showError(message) {
  const error = document.getElementById("form-error");
  error.textContent = message;
  error.hidden = false;
}

function saveSession(data) {
  localStorage.setItem("token", data.access_token);
  localStorage.setItem("username", data.username || "");
}

// sends the form fields as JSON and returns the response body, or throws the backend's error message
async function postForm(form, path) {
  const body = Object.fromEntries(new FormData(form));
  const response = await fetch(API_URL + path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body)
  });
  // a server crash returns plain text instead of JSON
  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    const error = new Error(
      typeof data.detail === "string"
        ? data.detail
        : "Something went wrong. Please try again."
    );

    error.status = response.status;
    throw error;
  }

  return data;
}

async function handleSubmit(event, path) {
  event.preventDefault();
  const form = event.target;

  // the forms use novalidate so we can show our own error message instead of the browser popup
  if (!form.checkValidity()) {
    showError("Please fill in every field with a valid value.");
    return;
  }

  const button = form.querySelector("button[type=submit]");
  button.disabled = true;

  try {
    const data = await postForm(form, path);

    if (!data.access_token) {
      showError("Account created. Check your email to confirm it, then log in.");
      return;
    }
    saveSession(data);
    location.href = "dashboard.html";
  } catch (error) {
    showError(error instanceof TypeError ? "Can't reach the server right now." : error.message);
  } finally {
    button.disabled = false;
  }
}


if (loginForm) {
  loginForm.addEventListener("submit", (event) => handleSubmit(event, "/login"));
}

if (registerForm) {
  registerForm.addEventListener("submit", (event) => handleSubmit(event, "/register"));
}

// every page with the navbar needs a logged-in user
if (navUsername) {
  navUsername.textContent =
    localStorage.getItem("username") || "Loading…";
}

 // getting teams from backend
async function loadTeams() {
  const teamList = document.getElementById("team-list");

  if (!teamList) {
    return;
  }

  const token = localStorage.getItem("token");

  try {
    const response = await fetch(API_URL + "/teams", {
      headers: {
        "Authorization": "Bearer " + token
      }
    });

    if (response.ok == false) {
      throw new Error("Failed to load teams");
    }

    const teams = await response.json();

    teamList.replaceChildren();

    // display the teams
    for (let i = 0; i < teams.length; i++) {
      const team = document.createElement("div");
      team.className = "card";
      team.textContent = teams[i].name || "Unnamed team";

      teamList.appendChild(team);
    }

    const empty = document.getElementById("teams-empty");
    if (empty) {
      empty.hidden = teams.length > 0;
    }

  } catch (error) {
    teamList.textContent = "Could not load teams";
    console.log(error);
  }
}

//commenting out for testing
//loadTeams();

// marketplace checkout
const checkoutStatus = document.getElementById("checkout-status");

function showCheckoutStatus(message, isError) {
  checkoutStatus.textContent = message;
  checkoutStatus.classList.toggle("checkout-status--error", isError);
  checkoutStatus.hidden = false;
}

function markPurchased(button) {
  button.textContent = "✓ Purchased";
  button.disabled = true;
  button.classList.add("btn--owned");
}

async function startCheckout(button) {
  button.disabled = true;

  try {
    const response = await fetch(API_URL + "/checkout", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + localStorage.getItem("token")
      },
      body: JSON.stringify({ team_id: button.dataset.team })
    });
    const data = await response.json().catch(() => ({}));

    if (response.status === 409) {
      markPurchased(button);
      showCheckoutStatus("You already own this team.", true);
      return;
    }

    if (!response.ok) {
      throw new Error(typeof data.detail === "string" ? data.detail : "Couldn't start checkout. Please try again.");
    }
    // Stripe hosts the payment page, so card details never touch our site
    location.href = data.url;
  } catch (error) {
    showCheckoutStatus(error instanceof TypeError ? "Can't reach the server right now." : error.message, true);
    button.disabled = false;
  }
}

if (checkoutStatus) {
  document.querySelectorAll("[data-team]").forEach((button) => {
    button.addEventListener("click", () => startCheckout(button));
  });

  // Stripe sends the user back with ?checkout=success or ?checkout=canceled
  const result = new URLSearchParams(location.search).get("checkout");
  if (result === "success") {
    // the team gets added by the webhook, which can land a few seconds after this page loads
    showCheckoutStatus("Thanks for your purchase! Your team will show up on your dashboard shortly.", false);
  } else if (result === "canceled") {
    showCheckoutStatus("Checkout canceled. You weren't charged.", true);
  }
}

// settings page: the user's OpenRouter key
const openRouterInput = document.getElementById("openrouter-key");
const openRouterStatus = document.getElementById("openrouter-status");

function showOpenRouterStatus(message, isError = false) {
  openRouterStatus.textContent = message;
  openRouterStatus.classList.toggle("status--error", isError);
}

async function loadOpenRouterStatus() {
  try {
    const result = await apiRequest("/openrouter/key");
    showOpenRouterStatus(result.saved ? "Key saved." : "");
  } catch (error) {
    showOpenRouterStatus(error.message, true);
  }
}

async function saveOpenRouterKey(button) {
  button.disabled = true;
  showOpenRouterStatus("Checking key...");

  try {
    await apiRequest("/openrouter/key", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key: openRouterInput.value })
    });
    // don't leave the key sitting on the page after it's saved
    openRouterInput.value = "";
    showOpenRouterStatus("Key saved.");
  } catch (error) {
    showOpenRouterStatus(error.message, true);
  } finally {
    button.disabled = false;
  }
}

if (openRouterInput) {
  const saveButton = document.querySelector("[data-target=openrouter-key]");
  saveButton.addEventListener("click", () => saveOpenRouterKey(saveButton));
  loadOpenRouterStatus();
}

// settings page: the user's Polymarket key (Key ID + Secret Key)
const polymarketKeyIdInput = document.getElementById("polymarket-key-id");
const polymarketSecretInput = document.getElementById("polymarket-secret");
const polymarketStatus = document.getElementById("polymarket-status");

function showPolymarketStatus(message, isError = false) {
  polymarketStatus.textContent = message;
  polymarketStatus.classList.toggle("status--error", isError);
}

async function loadPolymarketStatus() {
  try {
    const result = await apiRequest("/polymarket/key");
    let message = result.saved ? "Key saved." : "";
    // paper mode means trades are simulated, so tell the user why nothing hits the market
    if (result.mode === "paper") message = `${message} Trading is in paper mode right now.`;
    showPolymarketStatus(message.trim());
  } catch (error) {
    showPolymarketStatus(error.message, true);
  }
}


// Load active teams from the backend
async function LoadMarketplaceTeams() {

    const TeamContainer = document.getElementById(
        "marketplace-teams"
    );

    const Status = document.getElementById(
        "marketplace-status"
    );

    // Only run on the Marketplace page
    if (!TeamContainer || !Status) {
        return;
    }

    Status.hidden = false;
    Status.textContent = "Loading available teams...";

    try {
        const Teams = await apiRequest(
            "/marketplace/teams"
        );

        console.log("Marketplace Teams:", Teams);

        // if this fails, cards just show Buy and the backend 409 catches repeat purchases
        const OwnedTeams = await apiRequest("/my-teams").catch(() => []);
        const OwnedNames = new Set(OwnedTeams.map(function (Owned) {
            return Owned.name;
        }));

        TeamContainer.replaceChildren();

        if (Teams.length === 0) {
            Status.textContent =
                "No teams are currently available.";
            return;
        }

        Teams.forEach(function (Team) {
            CreateMarketplaceTeamCard(Team, OwnedNames.has(Team.name));
        });

        Status.hidden = true;

    } catch (error) {

        console.error(
            "Unable to load Marketplace Teams:",
            error
        );

        Status.hidden = false;
        Status.textContent =
            "Unable to load available teams.";
    }
}


// Create one marketplace card
function CreateMarketplaceTeamCard(Team, IsOwned) {

    const Container = document.getElementById(
        "marketplace-teams"
    );

    const Template = document.getElementById(
        "marketplace-team-template"
    );

    const Card = Template.content.cloneNode(true);

    // Display team information
    Card.querySelector(
        '[data-field="team-name"]'
    ).textContent = Team.name;

    Card.querySelector(
        '[data-field="team-description"]'
    ).textContent =
        Team.description || "No description available.";

    // Pricing is not currently stored in teams
    Card.querySelector(
        '[data-field="team-price"]'
    ).textContent = "$10.00";

    // owned teams can't be bought twice
    const BuyButton = Card.querySelector(
        '[data-action="purchase-team"]'
    );

    BuyButton.dataset.team = Team.id;

    if (IsOwned) {
        markPurchased(BuyButton);
    } else {
        BuyButton.textContent = "Buy Team";
        BuyButton.disabled = false;

        BuyButton.addEventListener("click", function () {
        startCheckout(BuyButton);
        });
    }

    Container.appendChild(Card);
}


async function savePolymarketKey(button) {
  button.disabled = true;
  showPolymarketStatus("Checking key...");

  try {
    await apiRequest("/polymarket/key", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        key_id: polymarketKeyIdInput.value,
        secret_key: polymarketSecretInput.value
      })
    });
    // don't leave either credential sitting on the page after it's saved
    polymarketKeyIdInput.value = "";
    polymarketSecretInput.value = "";
    showPolymarketStatus("Key saved.");
  } catch (error) {
    showPolymarketStatus(error.message, true);
  } finally {
    button.disabled = false;
  }
}

if (polymarketKeyIdInput) {
  const saveButton = document.querySelector("[data-target=polymarket-key-id]");
  saveButton.addEventListener("click", () => savePolymarketKey(saveButton));
  loadPolymarketStatus();
}

window.LoadMarketplaceTeams = LoadMarketplaceTeams;

// --------------------------------------------------------------------
// Admin panel access control
// --------------------------------------------------------------------

// Verify the user has admin permissions before choosing whether to show or hide. Exported to admin.js
export function getToken() {
  return localStorage.getItem("token");
}

// Sends a request to the backend API with the Authorization header if a token is present. Exported to admin.js.
export async function apiRequest(path, options = {}) {
  const token = getToken();

  const headers = {
    "Accept": "application/json",
    ...options.headers
  };

  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }

  const response = await fetch(API_URL + path, {
    ...options,
    headers
  });

  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    const detail =
      typeof data.detail === "string"
        ? data.detail
        : "Request failed";

    const error = new Error(
      `${detail} (${response.status})`
    );

    error.status = response.status;
    throw error;
  }

  return data;
}

// Fetches the current user's information from the backend API. Exported to admin.js.
export async function getCurrentUser() {
  const token = getToken();

  if (!token) {
    throw new Error("Not authenticated");
  }

  const response = await fetch(API_URL + "/users/me", {
    method: "GET",
    headers: {
      "Accept": "application/json",
      "Authorization": `Bearer ${token}`
    }
  });

  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    throw new Error(
      typeof data.detail === "string"
        ? data.detail
        : `Unable to load current user (${response.status}).`
    );
  }

  return data;
}

// Adds Admin nav item and shows/hides admin content based on the user's role
async function initializeAuthorization() {
  const adminNavItem = document.getElementById("admin-nav-item");
  const usernameElement = document.getElementById("nav-username");
  const adminContent = document.getElementById("admin-content");
  const loadingElement = document.getElementById("admin-loading");

  const requiresAdmin =
    document.body.dataset.requiresAdmin === "true";

  // Default to hidden until the backend confirms authorization.
  if (adminNavItem) {
    adminNavItem.hidden = true;
  }

  if (adminContent) {
    adminContent.hidden = true;
  }

  const token = getToken();

  if (!token) {
    if (usernameElement) {
      usernameElement.textContent = "Not signed in";
    }

    if (requiresAdmin) {
      location.replace("index.html");
    }

    return;
  }

  try {
    const user = await getCurrentUser();

    console.log("Current user response:", {
      id: user.id,
      username: user.username,
      role: user.role
    });

    const isAdmin =
      String(user.role || "").trim().toLowerCase() === "admin";

    if (usernameElement) {
      usernameElement.textContent =
        user.username ||
        localStorage.getItem("username") ||
        "User";
    }

    if (adminNavItem) {
      adminNavItem.hidden = !isAdmin;
    }

    // Sends user back to dashboard if they try to bruteforce admin.html without admin permissions
    if (requiresAdmin && !isAdmin) {
      location.replace("dashboard.html");
      return;
    }

    if (requiresAdmin && adminContent) {
      adminContent.hidden = false;
    }

    if (loadingElement) {
      loadingElement.hidden = true;
    }
  } catch (error) {
    console.error("Authorization initialization failed:", error);

    if (usernameElement) {
      usernameElement.textContent =
        localStorage.getItem("username") || "User";
    }

    if (loadingElement) {
      loadingElement.textContent =
        "Unable to verify administrator access.";
    }

    if (requiresAdmin) {
      // Give the status message time to render before redirecting.
      setTimeout(() => {
        location.replace("index.html");
      }, 1500);
    }
  }
}

// Both main.js and admin.js have code to load the dashboard. This skips the initialization in main.js if the user is an admin.
// It'll initialize and kick the normal user back to dashboard.html if not.
const isAdminPage =
  document.body.dataset.requiresAdmin === "true";

if (!isAdminPage) {
  initializeAuthorization();
}

if (document.getElementById("marketplace-teams")) {
    authReady.then(function (user) {
        if (user) {
            LoadMarketplaceTeams();

            // the webhook can land a few seconds after Stripe redirects back
            if (new URLSearchParams(location.search).get("checkout") === "success") {
                setTimeout(LoadMarketplaceTeams, 5000);
            }
        }
    });
}