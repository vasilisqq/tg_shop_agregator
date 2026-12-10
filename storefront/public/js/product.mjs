import { bindProductBack, restoreCatalogDocument } from "./catalog-history.mjs";
import { openStartupBox } from "./product-startup.mjs";
import { bindProductStats } from "./storefront-stats.mjs";
import { bindSellerDraft } from "./telegram-actions.mjs";

restoreCatalogDocument();
bindProductBack(document.querySelector(".product-back"));
const main = document.querySelector("main.product-page");
const productShown = bindProductStats(main);
bindSellerDraft(main);
if (document.querySelector("#product-gallery")) {
  const startup = document.getElementById("product-startup");
  openStartupBox(startup);
  import("./product-gallery.mjs?v=product-lead")
    .then(({ startProduct }) => startProduct(document, startup))
    .catch(() => { startup.hidden = true; })
    .then(() => productShown?.());
} else {
  productShown?.();
}
