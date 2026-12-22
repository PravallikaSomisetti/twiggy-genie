import { useState } from "react";
import { api } from "./api.js";

const ALLERGENS = ["dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"];
const CITIES = ["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"];

export default function Auth({ onToken }) {
  const [signup, setSignup] = useState(false);
  const [error, setError] = useState("");

  async function submit(e) {
    e.preventDefault();
    const f = new FormData(e.target);
    const body = { email: f.get("email"), password: f.get("password") };
    if (signup) {
      Object.assign(body, {
        diet: f.get("diet"), city: f.get("city"), address: f.get("address"),
        budget: Number(f.get("budget")), allergens: f.getAll("allergens"),
      });
    }
    try {
      onToken((await api(`/api/auth/${signup ? "signup" : "login"}`, null, body)).token);
    } catch (err) {
      setError(err.message);
    }
  }

  return (
    <form className="auth" onSubmit={submit}>
      <h1>Twiggy Genie</h1>
      <input name="email" type="email" placeholder="Email" required />
      <input name="password" type="password" placeholder="Password (8+ characters)" minLength={8} required />
      {signup && (
        <>
          <select name="city">{CITIES.map((c) => <option key={c}>{c}</option>)}</select>
          <input name="address" placeholder="Delivery address" />
          <select name="diet">
            <option value="veg">Vegetarian</option><option value="nonveg">Non-veg</option>
            <option value="jain">Jain</option><option value="eggetarian">Eggetarian</option>
          </select>
          <fieldset>
            <legend>Allergens</legend>
            {ALLERGENS.map((a) => (
              <label key={a}><input type="checkbox" name="allergens" value={a} /> {a.replace("_", " ")}</label>
            ))}
          </fieldset>
          <label>Usual budget ₹ <input name="budget" type="number" defaultValue={500} min={1} /></label>
        </>
      )}
      <button>{signup ? "Sign up" : "Log in"}</button>
      {error && <p className="error">{error}</p>}
      <button type="button" className="link" onClick={() => setSignup(!signup)}>
        {signup ? "I have an account" : "Create an account"}
      </button>
    </form>
  );
}
