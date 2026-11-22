<?php
// This script runs once inside the disposable Playground database after theme activation.
require '/wordpress/wp-load.php';

function preview_id($result) {
    if (is_wp_error($result)) {
        throw new RuntimeException($result->get_error_message());
    }
    return (int) $result;
}

function preview_product($season, $name, $price) {
    $term = term_exists($season, 'product_cat') ?: wp_insert_term(ucfirst($season), 'product_cat', ['slug' => $season]);
    if (is_wp_error($term)) throw new RuntimeException($term->get_error_message());
    $filename = $season . '.jpg';
    $upload = wp_upload_bits($filename, null, file_get_contents('/tmp/preview-' . $filename));
    if ($upload['error']) throw new RuntimeException($upload['error']);
    $photo = preview_id(wp_insert_attachment([
        'post_title' => $name, 'post_mime_type' => 'image/jpeg', 'post_status' => 'inherit',
    ], $upload['file'], 0, true));
    update_post_meta($photo, '_wp_attachment_image_alt', $name);
    require_once ABSPATH . 'wp-admin/includes/image.php';
    wp_update_attachment_metadata($photo, wp_generate_attachment_metadata($photo, $upload['file']));
    $product = new WC_Product_Simple();
    $product->set_name($name);
    $product->set_status('publish');
    $product->set_regular_price($price);
    $product->set_featured(true);
    $product->set_manage_stock(true);
    $product->set_stock_quantity(5);
    $product->set_category_ids([(int) $term['term_id']]);
    $product->set_image_id($photo);
    $product->set_short_description('Sample candle for the local storefront preview.');
    $product->save();
    return ['name' => $name, 'url' => $product->get_permalink()];
}

function preview_menu($location, $items) {
    $menu = preview_id(wp_create_nav_menu('Local preview ' . $location));
    foreach ($items as $label => $url) {
        preview_id(wp_update_nav_menu_item($menu, 0, [
            'menu-item-type' => 'custom', 'menu-item-title' => $label,
            'menu-item-url' => $url, 'menu-item-status' => 'publish',
        ]));
    }
    return $menu;
}

$primary = ['Home' => home_url('/')];
$policies = [];
$catalog = [];
$shop = null;
$is_candle = preg_match('/\bcandles?\b/i', str_replace(['-', '_'], ' ', get_stylesheet() . ' ' . wp_get_theme()->get('Name')));
if (class_exists('WooCommerce')) {
    update_option('woocommerce_coming_soon', 'no');
    WC_Install::create_pages();
    $shop = wc_get_page_permalink('shop');
    foreach (['shop', 'cart', 'checkout'] as $slug) {
        $primary[ucfirst($slug)] = wc_get_page_permalink($slug);
    }
    if ($is_candle && !wc_get_products(['limit' => 1, 'return' => 'ids'])) {
        $samples = ['spring' => ['Spring Blossom Candle', '18'], 'summer' => ['Summer Citrus Candle', '21'],
                    'autumn' => ['Autumn Amber Candle', '20'], 'winter' => ['Winter Pine Candle', '22']];
        foreach ($samples as $season => [$name, $price]) {
            $catalog[$season] = preview_product($season, $name, $price);
        }
    }
}
// WordPress needs page records to dispatch generated page-{slug}.php templates.
foreach (glob(get_stylesheet_directory() . '/page-*.php') as $template) {
    $slug = substr(basename($template, '.php'), 5);
    if ($slug === '' || ctype_digit($slug) || sanitize_title($slug) !== $slug) continue;
    $page = get_page_by_path($slug);
    $label = ucwords(str_replace('-', ' ', $slug));
    $id = $page ? $page->ID : preview_id(wp_insert_post([
        'post_type' => 'page', 'post_status' => 'publish', 'post_name' => $slug, 'post_title' => $label,
    ], true));
    $primary[$label] = get_permalink($id);
    if (preg_match('/shipping|return|polic|privacy|terms/', $slug)) $policies[$label] = get_permalink($id);
}
$locations = get_nav_menu_locations();
foreach (get_registered_nav_menus() as $location => $description) {
    if (!empty($locations[$location])) continue;
    $items = stripos($location . ' ' . $description, 'footer') !== false ? ($policies ?: $primary) : $primary;
    $locations[$location] = preview_menu($location, $items);
}
set_theme_mod('nav_menu_locations', $locations);
flush_rewrite_rules(false);
file_put_contents('/tmp/preview-store.json', wp_json_encode(['shop' => $shop, 'catalog' => (object) $catalog, 'candle' => (bool) $is_candle]));
