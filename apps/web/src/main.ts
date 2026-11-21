import { createApp } from "vue";
import App from "./App.vue";
import EvalApp from "./EvalApp.vue";
import TraceApp from "./TraceApp.vue";
import "./style.css";
import "./workspace.css";
import "./assistant.css";
const page =
  location.pathname === "/traces"
    ? TraceApp
    : location.pathname === "/eval"
      ? EvalApp
      : App;
createApp(page).mount("#app");
