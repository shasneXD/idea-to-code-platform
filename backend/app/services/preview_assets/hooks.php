<?php
add_filter('pre_wp_mail', '__return_false');
add_filter('template_include', function ($template) {
    if (is_front_page()) header('X-I2C-Theme: ' . get_stylesheet());
    return $template;
}, PHP_INT_MAX);
add_action('after_setup_theme', function () {
    if (is_file(get_stylesheet_directory() . '/woocommerce/archive-product.php')) add_theme_support('woocommerce');
}, 99);
// Generated candle shop cards use product_cat, while the archive's filter form reads filter_collection.
add_action('template_redirect', function () {
    if (!function_exists('wc_get_page_permalink') || empty($_GET['product_cat']) || !is_string($_GET['product_cat'])) return;
    $archive = get_stylesheet_directory() . '/woocommerce/archive-product.php';
    if (!is_file($archive) || strpos(file_get_contents($archive), 'filter_collection') === false) return;
    $shop = wc_get_page_permalink('shop');
    $requested = wp_parse_url(wp_unslash($_SERVER['REQUEST_URI']), PHP_URL_PATH);
    if (untrailingslashit($requested) !== untrailingslashit(wp_parse_url($shop, PHP_URL_PATH))) return;
    $url = remove_query_arg('product_cat');
    $url = add_query_arg('filter_collection', sanitize_title(wp_unslash($_GET['product_cat'])), $url);
    wp_safe_redirect($url, 302);
    exit;
}, 0);
