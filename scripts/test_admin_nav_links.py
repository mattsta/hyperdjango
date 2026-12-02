# hyper-test: unit
"""HyperAdmin's sidebar navigation extension point.

A custom admin page — a ``model_action`` view, a dashboard of one's own — had
no way into the navigation, so it was reachable only by typing its URL.
``HyperAdmin.add_nav_link`` is that way in.

What is pinned here:

  1. Empty by default: an admin nobody added a link to renders exactly the
     navigation it always did (Dashboard, and nothing extra).
  2. An added link renders in the sidebar's Navigation block, after Dashboard
     and before the Models block, with its label and href.
  3. Labels and URLs are ESCAPED — a link is rendered content, never markup, so
     a label carrying a tag cannot inject one.
  4. Adding the same link twice adds one entry: registration that runs twice
     (two installs in one process) must not double the sidebar.
  5. Order is insertion order.

Run: uv run hyper-test admin_nav_links
"""

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin, NavLink
from hyperdjango.admin.templates import TEMPLATE_DASHBOARD
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, run_main

#: The page request a rendered admin page is for: its form token is bound to it.
_PAGE = Request(method="GET", path="/admin/")


def _admin(title: str = "Nav Admin") -> HyperAdmin:
    app = HyperApp(title="admin-nav-links-fixture")
    return HyperAdmin(app, prefix="/admin", title=title, secret_key="x" * 32)


def _render_index(admin: HyperAdmin) -> str:
    ctx = admin._base_context(_PAGE)
    ctx["title"] = "Dashboard"
    return admin._render(TEMPLATE_DASHBOARD, ctx, request=_PAGE)


def test_empty_by_default() -> None:
    print("\n── Empty by default ──")
    admin = _admin()
    check("no links are registered", admin.nav_links == [], str(admin.nav_links))
    check(
        "the context carries an empty list",
        admin._base_context(_PAGE)["nav_links"] == [],
    )
    html = _render_index(admin)
    nav = html.split("Navigation</div>")[1].split("</div>")[0]
    check("the Navigation block holds only Dashboard", nav.count("<a ") == 1, nav)


def test_link_renders() -> None:
    print("\n── An added link renders ──")
    admin = _admin()
    link = admin.add_nav_link("Switch organization", "/admin/organizations/switcher/")
    check("add_nav_link returns the NavLink", isinstance(link, NavLink), str(link))
    check(
        "the link is listed",
        admin.nav_links
        == [NavLink("Switch organization", "/admin/organizations/switcher/")],
        str(admin.nav_links),
    )

    html = _render_index(admin)
    check(
        "the label renders in the page",
        "Switch organization" in html,
    )
    check(
        "the href renders",
        'href="/admin/organizations/switcher/"' in html,
    )
    nav_index = html.index('sidebar-section-title">Navigation')
    models_index = html.index('sidebar-section-title">Models')
    link_index = html.index("Switch organization")
    dashboard_index = html.index(">Dashboard<")
    check(
        "it sits in the Navigation block, after Dashboard",
        nav_index < dashboard_index < link_index < models_index,
        f"{nav_index} {dashboard_index} {link_index} {models_index}",
    )


def test_escaping() -> None:
    print("\n── Labels and URLs are escaped ──")
    admin = _admin()
    admin.add_nav_link(
        "<script>alert(1)</script>", '/admin/x/?q="><script>alert(2)</script>'
    )
    html = _render_index(admin)
    check(
        "a label carrying a tag is escaped",
        "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html,
        html[html.index("Navigation") : html.index("Navigation") + 320],
    )
    check(
        "a URL cannot break out of its attribute",
        '"><script>alert(2)</script>' not in html,
    )
    check(
        "no injected script tag survives anywhere",
        "alert(1)</script>" not in html and "alert(2)</script>" not in html,
    )


def test_idempotent_and_ordered() -> None:
    print("\n── Idempotent, and in insertion order ──")
    admin = _admin()
    admin.add_nav_link("Switch organization", "/admin/organizations/switcher/")
    admin.add_nav_link("Switch organization", "/admin/organizations/switcher/")
    check(
        "the same link added twice is one entry",
        len(admin.nav_links) == 1,
        str(admin.nav_links),
    )
    admin.add_nav_link("Reports", "/reports/")
    admin.add_nav_link("Status", "https://status.example/")
    check(
        "insertion order is preserved",
        [link.label for link in admin.nav_links]
        == ["Switch organization", "Reports", "Status"],
        str(admin.nav_links),
    )
    check(
        "the exposed list is a copy, so a caller cannot mutate the admin",
        (admin.nav_links.clear() or len(admin.nav_links)) == 3,
    )
    html = _render_index(admin)
    check(
        "an absolute off-site link renders as given",
        'href="https://status.example/"' in html,
    )


def test_org_admin_registers_the_switcher() -> None:
    print("\n── register_org_admin adds the switcher link ──")
    from hyperdjango.orgs.admin import ORG_SLUG, SWITCHER_ACTION
    from hyperdjango.orgs.policy import OrgPolicy
    from hyperdjango.orgs.service import OrgService

    admin = _admin()
    from hyperdjango.orgs.admin import register_org_admin

    register_org_admin(admin, service=OrgService(None, OrgPolicy()))
    check(
        "the switcher is in the navigation",
        NavLink("Switch organization", f"/admin/{ORG_SLUG}/{SWITCHER_ACTION}/")
        in admin.nav_links,
        str(admin.nav_links),
    )


def main() -> bool:
    test_empty_by_default()
    test_link_renders()
    test_escaping()
    test_idempotent_and_ordered()
    test_org_admin_registers_the_switcher()
    return finish()


if __name__ == "__main__":
    run_main(main)
