// Grouped navigation model for the admin sidebar. One source of truth for the sidebar and the
// quick-jump search. Keep labels short; icons are react-icons/fa (already a dependency).
import {
  FaTachometerAlt, FaCalendarCheck, FaCalendarAlt, FaBed, FaDoorOpen, FaBroom, FaTools,
  FaUsers, FaEnvelopeOpenText, FaWhatsapp, FaStar, FaMobileAlt, FaBullhorn,
  FaTags, FaPercent, FaUserTie, FaHandshake, FaGlobe,
  FaMoneyBillWave, FaCashRegister, FaChartBar, FaFileInvoice,
  FaShieldAlt, FaClipboardCheck, FaExclamationTriangle, FaHistory,
  FaBuilding, FaTruck, FaBoxes, FaTshirt,
  FaUserShield, FaUserCog, FaUserCheck, FaKey, FaCog, FaHourglassHalf, FaMoneyCheckAlt, FaFileInvoiceDollar,
  FaFileUpload,
} from "react-icons/fa";

export const NAV_GROUPS = [
  {
    label: "Front Desk",
    items: [
      { to: "/admin", label: "Dashboard", icon: FaTachometerAlt, end: true },
      { to: "/admin/bookings", label: "Bookings", icon: FaCalendarCheck },
      { to: "/admin/room-availability", label: "Availability", icon: FaCalendarAlt },
      { to: "/admin/rooms", label: "Rooms", icon: FaDoorOpen },
      { to: "/admin/room-types", label: "Room Types", icon: FaBed },
      { to: "/admin/housekeeping", label: "Housekeeping", icon: FaBroom, roles: ["admin", "housekeeper"] },
      { to: "/admin/maintenance", label: "Maintenance", icon: FaTools, roles: ["admin", "housekeeper"] },
    ],
  },
  {
    label: "Guests & Comms",
    items: [
      { to: "/admin/guests", label: "Guest Directory", icon: FaUsers },
      { to: "/admin/enquiries", label: "Enquiries", icon: FaEnvelopeOpenText },
      { to: "/admin/messaging", label: "WhatsApp", icon: FaWhatsapp },
      { to: "/admin/reviews", label: "Reviews", icon: FaStar },
      { to: "/admin/guest-portal", label: "Guest Portal", icon: FaMobileAlt },
      { to: "/admin/complaints", label: "Complaints", icon: FaBullhorn, roles: ["admin", "housekeeper"] },
    ],
  },
  {
    label: "Rates & Agents",
    items: [
      { to: "/admin/rate-plans", label: "Rate Plans", icon: FaTags },
      { to: "/admin/promotions", label: "Promotions", icon: FaPercent },
      { to: "/admin/travel-agents", label: "Travel Agents", icon: FaUserTie },
      { to: "/admin/agent-settlements", label: "Settlements", icon: FaHandshake },
      { to: "/admin/ota", label: "OTA Channels", icon: FaGlobe },
    ],
  },
  {
    label: "Money",
    items: [
      { to: "/admin/payments", label: "Payments", icon: FaMoneyBillWave, roles: ["admin", "accountant"] },
      { to: "/admin/ota-payments", label: "OTA Payments", icon: FaMoneyCheckAlt },
      // P2b: the accountant sees the accounting tabs only (the server enforces it too)
      { to: "/admin/ota-reports", label: "OTA Reports", icon: FaFileInvoiceDollar, roles: ["admin", "accountant"] },
      // v8z.9: the accountant sees it only while the admin allows it (Settings -> Accountant access)
      { to: "/admin/gommt-payment-file", label: "Go-MMT Payment File", icon: FaFileUpload, roles: ["admin", "accountant"],
        flag: "gommt_payment_upload" },
      { to: "/admin/cash-shift", label: "Cash / Shift", icon: FaCashRegister },
      { to: "/admin/dues", label: "Dues (pay later)", icon: FaHourglassHalf, roles: ["admin", "accountant"] },
      { to: "/admin/reports", label: "Reports", icon: FaChartBar, roles: ["admin", "accountant"] },
      { to: "/admin/documents", label: "Documents", icon: FaFileInvoice, roles: ["admin", "accountant"] },
    ],
  },
  {
    label: "Compliance & Risk",
    items: [
      { to: "/admin/fraud", label: "Fraud", icon: FaExclamationTriangle },
      { to: "/admin/compliance", label: "Compliance", icon: FaClipboardCheck },
      { to: "/admin/audit-log", label: "Audit Log", icon: FaHistory },
    ],
  },
  {
    label: "Back Office",
    items: [
      { to: "/admin/companies", label: "Companies", icon: FaBuilding },
      { to: "/admin/vendors", label: "Vendors", icon: FaTruck },
      { to: "/admin/inventory", label: "Inventory", icon: FaBoxes },
      { to: "/admin/linen", label: "Linen & Laundry", icon: FaTshirt },
    ],
  },
  {
    label: "People & Access",
    items: [
      { to: "/admin/staff", label: "Staff", icon: FaUsers },
      { to: "/admin/users", label: "Users", icon: FaUserCog },
      { to: "/admin/user-check", label: "User Check", icon: FaUserCheck },
      { to: "/admin/security-2fa", label: "2FA Security", icon: FaKey },
      { to: "/admin/settings", label: "Settings", icon: FaCog },
    ],
  },
];

// Flat list for the quick-jump search.
export const NAV_ITEMS = NAV_GROUPS.flatMap((g) =>
  g.items.map((it) => ({ ...it, group: g.label }))
);

// v4b8: routes a housekeeper may reach in web admin (untagged items are admin-only).
// The `supervisor` role was merged into `housekeeper` — one role cleans, inspects and signs
// off maintenance, so it needs these oversight screens.
// v8a: the accountant - Reports, Documents, Dues, Payments (read-only)
export const ACCOUNTANT_PATHS = NAV_ITEMS
  .filter((it) => it.roles && it.roles.includes("accountant"))
  .map((it) => it.to);

export const HOUSEKEEPER_PATHS = NAV_ITEMS
  .filter((it) => it.roles && it.roles.includes("housekeeper"))
  .map((it) => it.to);

// Nav groups visible to a given role. Admin sees everything; other roles see only tagged items.
// v8z.9: an item with a `flag` shows for a non-admin only while flags[flag] is true.
export function navGroupsForRole(role, flags = {}) {
  if (role === "admin" || !role) return NAV_GROUPS;
  return NAV_GROUPS
    .map((g) => ({ ...g, items: g.items.filter((it) => it.roles && it.roles.includes(role) && (!it.flag || flags[it.flag])) }))
    .filter((g) => g.items.length > 0);
}

export { FaShieldAlt, FaUserShield };
